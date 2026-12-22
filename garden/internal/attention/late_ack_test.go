package attention

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/veridian69/cairn/garden/internal/garden"
	"github.com/veridian69/cairn/garden/internal/gardenauth"
	"github.com/veridian69/cairn/garden/internal/transport"
)

// steppedGarden runs a step at an exact point of the acknowledgement sequence, in the calling
// goroutine, so each interleaving is forced rather than waited for. Counts start at 1. A step
// that returns an error replaces the gateway's answer.
type steppedGarden struct {
	GardenAPI
	acks, renewals         int
	beforeAck, beforeRenew func(n int) error
	afterAck               func(n int, err error) error
	// beforePoll runs in the status call that starts each poll of the session. Poll 1 leases the
	// first message; the next ones renew the lease while the host has not confirmed it.
	polls      int
	beforePoll func(n int) error
}

func (g *steppedGarden) Status(ctx context.Context) (garden.StatusResult, error) {
	g.polls++
	if g.beforePoll != nil {
		if err := g.beforePoll(g.polls); err != nil {
			return garden.StatusResult{}, err
		}
	}
	return g.GardenAPI.Status(ctx)
}

func (g *steppedGarden) Acknowledge(ctx context.Context, a garden.AckArgs) error {
	g.acks++
	if g.beforeAck != nil {
		if err := g.beforeAck(g.acks); err != nil {
			return err
		}
	}
	err := g.GardenAPI.Acknowledge(ctx, a)
	if g.afterAck != nil {
		return g.afterAck(g.acks, err)
	}
	return err
}

func (g *steppedGarden) renewal() error {
	g.renewals++
	if g.beforeRenew != nil {
		return g.beforeRenew(g.renewals)
	}
	return nil
}

func (g *steppedGarden) Heartbeat(ctx context.Context, a garden.HeartbeatArgs) (garden.HeartbeatResult, error) {
	if a.Renew {
		if err := g.renewal(); err != nil {
			return garden.HeartbeatResult{}, err
		}
	}
	return g.GardenAPI.Heartbeat(ctx, a)
}

// Poll counts only the poll that asks for the lease: the runner's own polls wait for a message.
func (g *steppedGarden) Poll(ctx context.Context, a garden.PollArgs) (garden.PollResult, error) {
	if a.Renew && a.WaitSeconds == 0 {
		if err := g.renewal(); err != nil {
			return garden.PollResult{}, err
		}
	}
	return g.GardenAPI.Poll(ctx, a)
}

// lateAck is bob's session on a real gateway, with two messages from alice waiting for it, and a
// second consumer that can take bob's identity.
type lateAck struct {
	t         *testing.T
	db        *sql.DB
	api       *steppedGarden
	session   *Remote
	consumer  string
	other     *garden.Client
	otherID   string
	delivered []string
	// renewEvery is the runner's renewal interval; zero means no renewal during the test.
	renewEvery time.Duration
}

// centralGarden starts a real gateway over a fresh stream for alice and bob. The database is the
// gateway's own, so that a test can let a lease run out without waiting for it.
func centralGarden(t *testing.T) (endpoint string, scope gardenauth.Scope, db *sql.DB) {
	t.Helper()
	ctx := context.Background()
	scope = gardenauth.Scope{Realm: "test", Segments: []gardenauth.Segment{}}
	principals := map[string]string{"alice-token": e2eAlicePrincipal, "bob-token": e2eBobPrincipal}
	auth := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"instance_id": e2eInstance, "product_version": "0.1.0",
			"contract_identity": "cairn.memory/v2", "contract_digest": strings.Repeat("a", 64),
			"mcp_contract_digest": strings.Repeat("b", 64), "principal_id": principals[strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")],
			"principal_kind": "workload", "scope": scope, "classification": "internal",
			"permissions":  map[string]bool{"retrieve": true, "ingest": true, "promote": false, "invalidate": false},
			"evaluated_at": "2026-09-17T00:00:00.000000Z", "permission_basis": "current_grants_only",
		})
	}))
	t.Cleanup(auth.Close)
	dir := t.TempDir()
	nats, err := transport.NewServer(dir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nats.Stop)
	stream, err := transport.NewStream(nats.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(stream.Close)
	daemonURL := filepath.Join(dir, "daemon.url")
	if err := os.WriteFile(daemonURL, []byte(nats.ClientURL()), 0600); err != nil {
		t.Fatal(err)
	}
	central, err := garden.New(ctx, garden.Config{
		Listen: "127.0.0.1:0", DataDir: dir, DaemonURLFile: daemonURL,
		Auth:       gardenauth.Config{Endpoint: auth.URL + "/memory/v2/diagnose", InstanceID: e2eInstance, Scope: scope, Classification: "internal"},
		Principals: map[string]string{e2eAlicePrincipal: "alice", e2eBobPrincipal: "bob"},
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = central.Close() })
	server := httptest.NewServer(central.Handler())
	t.Cleanup(server.Close)
	db, err = sql.Open("sqlite", filepath.Join(dir, "state.db")+"?_pragma=busy_timeout(5000)")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = db.Close() })
	return server.URL + "/mcp", scope, db
}

func newLateAck(t *testing.T, harness bool) *lateAck {
	t.Helper()
	ctx := context.Background()
	endpoint, scope, db := centralGarden(t)
	dial := func(token string) *garden.Client {
		client, err := garden.Dial(ctx, garden.ClientConfig{Endpoint: endpoint, Token: token})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = client.Close() })
		return client
	}

	l := &lateAck{t: t, db: db, consumer: uuid.NewString(), other: dial("bob-token"), otherID: uuid.NewString()}
	l.api = &steppedGarden{GardenAPI: dial("bob-token")}
	l.session = &Remote{
		api:     l.api,
		profile: Profile{InstanceID: e2eInstance, Scope: scope, Classification: "internal", Participant: "bob"},
	}
	if harness {
		l.session.harness, l.session.consumer, l.session.nudge = true, l.consumer, make(chan struct{}, 1)
		l.session.deliverable = true
		if err := l.session.takeLease(ctx); err != nil {
			t.Fatal(err)
		}
	}
	alice := dial("alice-token")
	for _, content := range []string{"first", "second"} {
		if _, err := alice.Send(ctx, garden.SendArgs{Content: content, Recipients: []string{"bob"}}); err != nil {
			t.Fatal(err)
		}
	}
	return l
}

// expire lets the lease run out, as 120 seconds of sleep do.
func (l *lateAck) expire() {
	l.t.Helper()
	if _, err := l.db.Exec("UPDATE garden_inbox SET lease_until=0"); err != nil {
		l.t.Fatal(err)
	}
}

// otherPolls takes or renews the lease for the other consumer and returns what it is given.
func (l *lateAck) otherPolls() (content, receipt string) {
	l.t.Helper()
	result, err := l.other.Poll(context.Background(), garden.PollArgs{ConsumerID: l.otherID})
	if err != nil {
		l.t.Fatalf("other consumer's poll = %v", err)
	}
	if result.Message == nil {
		return "", ""
	}
	return result.Message.Content, result.Receipt
}

func (l *lateAck) otherAcknowledges(receipt string) {
	l.t.Helper()
	if err := l.other.Acknowledge(context.Background(), garden.AckArgs{ConsumerID: l.otherID, Receipt: receipt}); err != nil {
		l.t.Fatalf("other consumer's acknowledgement = %v", err)
	}
}

// run delivers until the second message has been acknowledged or delivery ends. The lease runs
// out while the first message waits for the host's confirmation; onFirst runs just after that.
func (l *lateAck) run(onFirst func()) error {
	renewEvery := l.renewEvery
	if renewEvery == 0 {
		renewEvery = time.Hour
	}
	stop := make(chan struct{})
	host := deliveryFunc(func(_ context.Context, e Event) error {
		var message garden.Message
		if err := json.Unmarshal(e.Payload, &message); err != nil {
			return err
		}
		l.delivered = append(l.delivered, message.Content)
		if message.Content == "second" {
			close(stop)
			return nil
		}
		l.expire()
		if onFirst != nil {
			onFirst()
		}
		return nil
	})
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	return Runner{Inbox: l.session, Host: host, ConsumerID: l.consumer, Stop: stop, retryAfter: time.Millisecond, renewEvery: renewEvery}.Run(ctx)
}

func (l *lateAck) requireDelivered(want ...string) {
	l.t.Helper()
	if !slices.Equal(l.delivered, want) {
		l.t.Fatalf("host was given %q, want %q", l.delivered, want)
	}
}

// requireCarriedOn checks that both messages reached the host once and none is left.
func (l *lateAck) requireCarriedOn(err error) {
	l.t.Helper()
	if err != nil {
		l.t.Fatalf("delivery ended with %v although nobody took the identity", err)
	}
	l.requireDelivered("first", "second")
	l.expire()
	if content, _ := l.otherPolls(); content != "" {
		l.t.Fatalf("%q is still pending after its acknowledgement", content)
	}
}

// requireLost checks that the session became status-only, sent want acknowledgements and left the
// identity with the other consumer.
func (l *lateAck) requireLost(err error, want int) {
	l.t.Helper()
	if err == nil || !l.session.isTaken() || !strings.Contains(err.Error(), "taken over") {
		l.t.Fatalf("delivery ended with %v, taken = %v; want the takeover message", err, l.session.isTaken())
	}
	l.requireDelivered("first")
	if l.api.acks != want {
		l.t.Fatalf("session sent %d acknowledgements, want %d", l.api.acks, want)
	}
	var holder string
	if err := l.db.QueryRow("SELECT consumer FROM garden_inbox WHERE name='bob'").Scan(&holder); err != nil {
		l.t.Fatal(err)
	}
	if holder != l.otherID {
		l.t.Fatal("the session renewed its lease over the other consumer")
	}
	// Once lost, it neither acknowledges nor renews again.
	renewals := l.api.renewals
	if err := l.session.Ack(context.Background(), l.consumer, uuid.NewString()); err == nil || !strings.Contains(err.Error(), "taken over") {
		l.t.Fatalf("acknowledgement by a status-only session = %v", err)
	}
	if l.api.acks != want || l.api.renewals != renewals {
		l.t.Fatal("a status-only session still acknowledges or renews")
	}
}

// bothSessions runs a test for a harness session, which renews by heartbeat, and for a --profile
// session, which renews by polling.
func bothSessions(t *testing.T, test func(t *testing.T, l *lateAck)) {
	for _, harness := range []bool{true, false} {
		t.Run(fmt.Sprintf("harness=%v", harness), func(t *testing.T) { test(t, newLateAck(t, harness)) })
	}
}

func TestLateAckOnALeaseNobodyTookCarriesOn(t *testing.T) {
	bothSessions(t, func(t *testing.T, l *lateAck) {
		l.requireCarriedOn(l.run(nil))
		if l.api.acks != 3 || l.api.renewals != 1 {
			t.Fatalf("%d acknowledgements and %d renewals, want 3 and 1", l.api.acks, l.api.renewals)
		}
	})
}

// The other consumer takes the identity at each point of the sequence. It must then hold it alone,
// with nothing lost and nothing given to it again. It has already acknowledged the message in the
// harness runs and still has it pending in the others: the gateway cannot tell the two kinds of
// session apart, so the four combinations would only repeat these two.
func TestTakeoverAroundALateAckLeavesTheMessageToTheNewHolder(t *testing.T) {
	for _, point := range []struct {
		name string
		acks int
		set  func(l *lateAck, takeover func()) (onFirst func())
	}{
		{"before the acknowledgement", 1, func(_ *lateAck, takeover func()) func() { return takeover }},
		{"before the renewal", 1, func(l *lateAck, takeover func()) func() {
			l.api.beforeRenew = func(int) error { takeover(); return nil }
			return nil
		}},
		{"before the repeated acknowledgement", 2, func(l *lateAck, takeover func()) func() {
			l.api.beforeAck = func(n int) error {
				if n == 2 {
					takeover()
				}
				return nil
			}
			return nil
		}},
		{"after a failed renewal", 2, func(l *lateAck, takeover func()) func() {
			l.api.beforeRenew = func(n int) error {
				if n > 1 {
					return nil
				}
				takeover()
				return &garden.Error{Code: "unavailable", Message: "no answer"}
			}
			return nil
		}},
	} {
		t.Run(point.name, func(t *testing.T) {
			bothSessions(t, func(t *testing.T, l *lateAck) {
				acknowledged := l.session.harness
				takeover := func() {
					l.expire()
					content, receipt := l.otherPolls()
					if content != "first" {
						t.Fatalf("the new holder is given %q, want the unacknowledged first message", content)
					}
					if acknowledged {
						l.otherAcknowledges(receipt)
					}
				}
				l.requireLost(l.run(point.set(l, takeover)), point.acks)
				want := []string{"first", "second"}
				if acknowledged {
					want = want[1:]
				}
				for _, message := range want {
					content, receipt := l.otherPolls()
					if content != message {
						t.Fatalf("the new holder is given %q, want %q", content, message)
					}
					l.otherAcknowledges(receipt)
				}
			})
		})
	}
}

// Once the repeated acknowledgement is stored, a takeover finds the next message, not this one.
func TestTakeoverAfterARepeatedAckDoesNotDeliverAgain(t *testing.T) {
	bothSessions(t, func(t *testing.T, l *lateAck) {
		l.api.afterAck = func(n int, err error) error {
			if n == 2 {
				l.expire()
				if content, _ := l.otherPolls(); content != "second" {
					t.Fatalf("the new holder is given %q, want the second message", content)
				}
			}
			return err
		}
		l.requireLost(l.run(nil), 2)
	})
}

// A renewal that gets no answer decides nothing: the runner tries again, without the host.
func TestFailedRenewalDuringALateAckIsRetried(t *testing.T) {
	bothSessions(t, func(t *testing.T, l *lateAck) {
		l.api.beforeRenew = func(n int) error {
			if n <= 2 {
				return &garden.Error{Code: "unavailable", Message: "no answer"}
			}
			return nil
		}
		l.requireCarriedOn(l.run(nil))
		if l.api.renewals != 3 {
			t.Fatalf("%d renewals, want 3", l.api.renewals)
		}
	})
}

// The gateway stored the acknowledgement but its answer was lost, and the lease then ran out.
func TestLostAnswerToAnAckBeforeTheLeaseExpiresCarriesOn(t *testing.T) {
	bothSessions(t, func(t *testing.T, l *lateAck) {
		l.api.beforeAck = func(n int) error {
			if n > 1 {
				return nil
			}
			// The lease is live for the first acknowledgement only.
			_, err := l.db.Exec("UPDATE garden_inbox SET lease_until=?", time.Now().Add(time.Hour).UnixNano())
			return err
		}
		l.api.afterAck = func(n int, err error) error {
			if n == 1 {
				if err != nil {
					t.Fatalf("first acknowledgement = %v", err)
				}
				l.expire()
				return &garden.Error{Code: "unavailable", Message: "no answer"}
			}
			return err
		}
		l.requireCarriedOn(l.run(nil))
	})
}

// A refusal that a renewed lease does not cure is final, also when the lease ran out a second
// time before the repeat. The message then stays pending.
func TestAckIsRepeatedOnlyOnce(t *testing.T) {
	bothSessions(t, func(t *testing.T, l *lateAck) {
		l.api.beforeAck = func(int) error { l.expire(); return nil }
		if err := l.run(nil); !errors.Is(err, ErrRejected) || l.api.acks != 2 {
			t.Fatalf("delivery ended with %v after %d acknowledgements, want ErrRejected after 2", err, l.api.acks)
		}
		l.requireDelivered("first")
		l.expire()
		if content, _ := l.otherPolls(); content != "first" {
			t.Fatalf("%q is pending, want the first message", content)
		}
	})
}

var errNoAnswer = &garden.Error{Code: "unavailable", Message: "no answer"}

// outage makes the gateway unreachable for the renewals from poll 2 on, until back reports true
// for a poll. The lease has run out by then. The host confirms the first message when poll
// confirmAt starts, or never if it is zero; it is then released when delivery ends.
func (l *lateAck) outage(confirmAt int, back func(n int) bool) error {
	expired, confirm, ended := make(chan struct{}), make(chan struct{}), make(chan struct{})
	l.renewEvery = time.Millisecond
	l.api.beforePoll = func(n int) error {
		if n == 1 {
			return nil
		}
		<-expired
		if n == confirmAt {
			close(confirm)
		}
		if !back(n) {
			return errNoAnswer
		}
		return nil
	}
	defer close(ended)
	return l.run(func() {
		close(expired)
		select {
		case <-confirm:
		case <-ended:
		}
	})
}

// The gateway was away for longer than the lease while the host was still confirming. Its first
// answered renewal restores the lease, so the acknowledgement is accepted at once.
func TestOutageWhileTheHostConfirmsCarriesOn(t *testing.T) {
	bothSessions(t, func(t *testing.T, l *lateAck) {
		l.requireCarriedOn(l.outage(5, func(n int) bool { return n >= 4 }))
		if l.api.acks != 2 || l.api.renewals != 0 {
			t.Fatalf("%d acknowledgements and %d renewals after a refusal, want 2 and 0", l.api.acks, l.api.renewals)
		}
	})
}

// Somebody took the identity during the outage, and may have gone again. The first answered
// renewal finds out, and the message is the new holder's.
func TestTakeoverDuringAnOutageWhileTheHostConfirms(t *testing.T) {
	for _, gone := range []bool{false, true} {
		t.Run(fmt.Sprintf("gone=%v", gone), func(t *testing.T) {
			bothSessions(t, func(t *testing.T, l *lateAck) {
				err := l.outage(0, func(n int) bool {
					if n == 4 {
						if content, _ := l.otherPolls(); content != "first" {
							t.Fatalf("the new holder is given %q, want the first message", content)
						}
						if gone {
							l.expire()
						}
					}
					return n >= 4
				})
				if !errors.Is(err, ErrUncertain) || l.api.polls != 4 {
					t.Fatalf("delivery ended with %v at poll %d, want ErrUncertain at 4", err, l.api.polls)
				}
				stop := make(chan struct{})
				close(stop)
				if stood := l.session.StandDown(context.Background(), err, stop); stood != nil {
					t.Fatalf("stand down after a takeover = %v", stood)
				}
				l.requireLost(l.session.DeliveryEnded(err), 0)
				for _, want := range []string{"first", "second"} {
					content, receipt := l.otherPolls()
					if content != want {
						t.Fatalf("the new holder is given %q, want %q", content, want)
					}
					l.otherAcknowledges(receipt)
				}
			})
		})
	}
}

// The host confirms while the gateway is still away. Only the acknowledgement is repeated until
// the gateway is back, never the host call.
func TestConfirmationDuringAnOutageIsAcknowledgedAfterIt(t *testing.T) {
	for _, taken := range []bool{false, true} {
		t.Run(fmt.Sprintf("taken=%v", taken), func(t *testing.T) {
			bothSessions(t, func(t *testing.T, l *lateAck) {
				l.api.beforeAck = func(n int) error {
					if n < 3 {
						return errNoAnswer
					}
					if n == 3 && taken {
						if content, _ := l.otherPolls(); content != "first" {
							t.Fatalf("the new holder is given %q, want the first message", content)
						}
					}
					return nil
				}
				err := l.outage(3, func(int) bool { return l.api.acks >= 3 })
				if taken {
					l.requireLost(err, 3)
					return
				}
				l.requireCarriedOn(err)
				// Two unanswered, one refused for the expired lease, one accepted; then the second message.
				if l.api.acks != 5 || l.api.renewals != 1 {
					t.Fatalf("%d acknowledgements and %d renewals after a refusal, want 5 and 1", l.api.acks, l.api.renewals)
				}
			})
		})
	}
}

// The OpenCode plugin reports a failed injection while a renewal is under way, so the renewal finds
// the session not deliverable. That says nothing about the message: it stays pending, and the host
// is given it again once the plugin reports a session, unless another session took the identity.
func TestFailedInjectionDuringARenewalKeepsTheSession(t *testing.T) {
	for _, taken := range []bool{false, true} {
		t.Run(fmt.Sprintf("taken=%v", taken), func(t *testing.T) {
			l := newLateAck(t, true)
			l.session.awaitSession, l.session.idleWait = true, time.Millisecond
			called, failed, stop := make(chan struct{}), make(chan struct{}), make(chan struct{})
			l.api.beforePoll = func(n int) error {
				switch n {
				case 2: // the renewal, with the host call under way
					<-called
					l.session.DeliveryFailed("session busy")
					close(failed)
				case 3: // the runner's next poll, after the host call has ended
					if taken {
						l.expire()
						if content, _ := l.otherPolls(); content != "first" {
							t.Errorf("the new holder is given %q, want the first message", content)
						}
					}
					l.session.SessionReported("ses_1")
				}
				return nil
			}
			host := deliveryFunc(func(ctx context.Context, e Event) error {
				var message garden.Message
				if err := json.Unmarshal(e.Payload, &message); err != nil {
					return err
				}
				l.delivered = append(l.delivered, message.Content)
				switch len(l.delivered) {
				case 1:
					close(called)
					select {
					case <-failed:
						return ErrUnavailable
					case <-ctx.Done():
						return ErrUncertain
					}
				case 3:
					close(stop)
				}
				return nil
			})
			ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
			defer cancel()
			err := Runner{Inbox: l.session, Host: host, ConsumerID: l.consumer, Stop: stop, retryAfter: time.Millisecond, renewEvery: 250 * time.Millisecond}.Run(ctx)
			if taken {
				l.requireLost(l.session.DeliveryEnded(err), 0)
				return
			}
			if err != nil {
				t.Fatalf("delivery ended with %v although nobody took the identity", err)
			}
			l.requireDelivered("first", "first", "second")
			if l.api.acks != 2 {
				t.Fatalf("%d acknowledgements, want 2", l.api.acks)
			}
			l.expire()
			if content, _ := l.otherPolls(); content != "" {
				t.Fatalf("%q is still pending after its acknowledgement", content)
			}
		})
	}
}

// A session that never becomes deliverable waits in the runner; it does not end.
func TestRunnerWaitsWhileTheSessionIsNotDeliverable(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	stop := make(chan struct{})
	notYet := func() (*Pending, error) { return nil, errNotDeliverable }
	inbox := &scriptedInbox{called: make(chan struct{}), steps: []func() (*Pending, error){notYet, notYet, func() (*Pending, error) {
		close(stop)
		return notYet()
	}}}
	close(inbox.called)
	host := deliveryFunc(func(context.Context, Event) error { t.Error("the host was called"); return nil })
	if err := (Runner{Inbox: inbox, Host: host, ConsumerID: "consumer", Stop: stop}).Run(ctx); err != nil || inbox.polls != 3 {
		t.Fatalf("runner ended with %v after %d polls, want nil after 3", err, inbox.polls)
	}
}

// scriptedInbox answers each poll with the next step and counts the acknowledgements. The first
// renewal waits until the host has been called.
type scriptedInbox struct {
	called      chan struct{}
	steps       []func() (*Pending, error)
	polls, acks int
}

func (i *scriptedInbox) Poll(context.Context, string) (*Pending, error) {
	i.polls++
	if i.polls == 2 {
		<-i.called
	}
	return i.steps[i.polls-1]()
}

func (i *scriptedInbox) Ack(context.Context, string, string) error { i.acks++; return nil }

// Only an unanswered renewal is waited out. Any other answer than the message in hand, before or
// after an outage, leaves the delivery uncertain: it is not acknowledged and not given to the
// host again.
func TestOnlyAnUnansweredRenewalIsWaitedOut(t *testing.T) {
	inHand := Pending{Event: Event{ID: "m", Payload: json.RawMessage(`{}`)}, Receipt: "receipt", Generation: "g"}
	answer := func(change func(*Pending)) func() (*Pending, error) {
		return func() (*Pending, error) { p := inHand; change(&p); return &p, nil }
	}
	refuse := func(err error) func() (*Pending, error) {
		return func() (*Pending, error) { return nil, err }
	}
	same := answer(func(*Pending) {})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	for name, steps := range map[string][]func() (*Pending, error){
		"another message after an outage":    {same, refuse(ErrUnavailable), answer(func(p *Pending) { p.Event.ID = "other" })},
		"another receipt after an outage":    {same, refuse(ErrUnavailable), answer(func(p *Pending) { p.Receipt = "other" })},
		"another generation after an outage": {same, refuse(ErrUnavailable), answer(func(p *Pending) { p.Generation = "other" })},
		"no message after an outage":         {same, refuse(ErrUnavailable), refuse(nil)},
		"a refusal after an outage":          {same, refuse(ErrUnavailable), refuse(ErrRejected)},
		"a refusal":                          {same, refuse(ErrRejected)},
		"no message once deliverable again":  {same, refuse(errNotDeliverable), refuse(nil)},
		"a busy inbox":                       {same, refuse(ErrBusy)},
		"a cancelled context": {same, func() (*Pending, error) {
			cancel()
			return nil, ErrUnavailable
		}},
	} {
		t.Run(name, func(t *testing.T) {
			runCtx := context.Background()
			if name == "a cancelled context" {
				runCtx = ctx
			}
			inbox := &scriptedInbox{steps: steps, called: make(chan struct{})}
			var calls atomic.Int32
			host := deliveryFunc(func(ctx context.Context, _ Event) error {
				if calls.Add(1) == 1 {
					close(inbox.called)
				}
				<-ctx.Done()
				return ErrUncertain
			})
			err := Runner{Inbox: inbox, Host: host, ConsumerID: "consumer", renewEvery: time.Millisecond}.Run(runCtx)
			if !errors.Is(err, ErrUncertain) || inbox.polls != len(steps) || inbox.acks != 0 {
				t.Fatalf("delivery ended with %v after %d polls and %d acknowledgements, want ErrUncertain after %d and 0", err, inbox.polls, inbox.acks, len(steps))
			}
			if n := calls.Load(); n != 1 {
				t.Fatalf("host called %d times, want once", n)
			}
		})
	}
}
