package attention

import (
	"context"
	"errors"
	"time"
)

// Pending carries a principal-bound Garden receipt, never a host authority.
type Pending struct {
	Event      Event
	Receipt    string
	Generation string
}

// errNotDeliverable is a poll that never reached the inbox, because the session cannot receive
// messages at present. Unlike an empty answer, it says nothing about a message in delivery.
var errNotDeliverable = errors.New("session is not deliverable")

type Inbox interface {
	Poll(context.Context, string) (*Pending, error)
	Ack(context.Context, string, string) error
}

type lifecycleHost interface {
	Done() <-chan struct{}
}

// Runner processes one delivery at a time and renews its consumer lease while
// the host is accepting it. It never retries an ambiguous host submission.
type Runner struct {
	Inbox      Inbox
	Host       Host
	ConsumerID string
	// Stop, when closed, ends Run between deliveries with a nil error: a delivery in flight and
	// its acknowledgement finish first, and a waiting poll or retry wait is abandoned.
	Stop       <-chan struct{}
	retryAfter time.Duration
	renewEvery time.Duration
}

func (r Runner) Run(ctx context.Context) error {
	if r.Inbox == nil || r.Host == nil || r.ConsumerID == "" {
		return errors.New("incomplete attention runner")
	}
	if r.retryAfter <= 0 {
		r.retryAfter = 2 * time.Second
	}
	if r.renewEvery <= 0 {
		r.renewEvery = 30 * time.Second
	}
	if host, ok := r.Host.(lifecycleHost); ok {
		done := host.Done()
		if done != nil {
			var cancel context.CancelFunc
			ctx, cancel = context.WithCancel(ctx)
			defer cancel()
			select {
			case <-done:
				cancel()
			default:
				go func() {
					select {
					case <-done:
						cancel()
					case <-ctx.Done():
					}
				}()
			}
		}
	}
	// idle covers the waits between deliveries, which Stop may cut short; deliveries and their
	// acknowledgements keep ctx.
	idle, stopIdle := context.WithCancel(ctx)
	defer stopIdle()
	if r.Stop != nil {
		go func() {
			select {
			case <-r.Stop:
				stopIdle()
			case <-idle.Done():
			}
		}()
	}
	for {
		if idle.Err() != nil {
			return nil
		}
		pending, err := r.Inbox.Poll(idle, r.ConsumerID)
		if err != nil && !errors.Is(err, errNotDeliverable) {
			if idle.Err() != nil {
				return nil
			}
			if errors.Is(err, ErrUnavailable) || errors.Is(err, ErrBusy) {
				if !pause(idle, r.retryAfter) {
					return nil
				}
				continue
			}
			return err
		}
		if pending == nil {
			if !pause(idle, 100*time.Millisecond) {
				return nil
			}
			continue
		}
		err = r.deliver(ctx, *pending)
		if ctx.Err() != nil {
			return ErrUncertain
		}
		if errors.Is(err, ErrBusy) || errors.Is(err, ErrUnavailable) {
			wait := r.retryAfter
			var after RetryAfter
			if errors.As(err, &after) {
				wait = time.Duration(after)
			}
			if !pause(idle, wait) {
				return nil
			}
			continue
		}
		if err != nil {
			return err
		}
		// After acceptance only retry the idempotent ACK, never the host call.
		for {
			err = r.Inbox.Ack(ctx, r.ConsumerID, pending.Receipt)
			if err == nil {
				break
			}
			if ctx.Err() != nil {
				return ErrUncertain
			}
			if !errors.Is(err, ErrUnavailable) {
				return err
			}
			if !pause(ctx, r.retryAfter) {
				return ErrUncertain
			}
		}
	}
}

func (r Runner) deliver(ctx context.Context, pending Pending) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- r.Host.Deliver(ctx, pending.Event) }()
	tick := time.NewTicker(r.renewEvery)
	defer tick.Stop()
	for {
		select {
		case err := <-done:
			return err
		case <-ctx.Done():
			return ErrUncertain
		case <-tick.C:
			current, err := r.Inbox.Poll(ctx, r.ConsumerID)
			if (errors.Is(err, ErrUnavailable) || errors.Is(err, errNotDeliverable)) && ctx.Err() == nil {
				// No answer says nothing about the lease or the message. The next renewal finds out,
				// or the acknowledgement does if the host accepts first. A session that stopped being
				// deliverable has a failed host call, whose result is read next.
				continue
			}
			if err != nil || current == nil || current.Receipt != pending.Receipt || current.Generation != pending.Generation || current.Event.ID != pending.Event.ID {
				return ErrUncertain
			}
		}
	}
}

func pause(ctx context.Context, d time.Duration) bool {
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}
