package login

import (
	"encoding/json"
	"errors"
	"io"
	"io/fs"
	"net/netip"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"time"

	"github.com/veridian69/cairn/garden/internal/invite"
)

// MaxPending is the maximum number of unapproved requests per gateway.
const MaxPending = 16

// MaxPendingPerSource caps pending requests from one IPv4 address or IPv6 /64.
const MaxPendingPerSource = 2

// Lifetime is the time from first contact to the expiry of both the request and its approval.
const Lifetime = 10 * time.Minute

// ApprovalWindow reserves time for issuance, gateway reload and collection.
const ApprovalWindow = 2 * time.Minute

const recordSuffix = ".login.json"
const tempRecord = ".garden-login-write.tmp"

var (
	// ErrMissing reports a denied, unknown or expired request.
	ErrMissing = errors.New("the Garden login request was denied or has expired")
	// ErrFull reports a queue that has reached MaxPending.
	ErrFull = errors.New("all 16 Garden login slots are occupied; try again later")
	// ErrSourceFull reports a source that already has two pending requests.
	ErrSourceFull = errors.New("this source already has two pending Garden logins; try again later")
	// ErrTooLate reports a request too close to expiry for approval.
	ErrTooLate = errors.New("the Garden login request has less than two minutes left; ask the requester to start again")
	// ErrConflict reports an attempt to change a request under the same public key.
	ErrConflict = errors.New("this public key already has a conflicting Garden login request")
)

// Request is the stored login, with an Approval only after issuance.
type Request struct {
	ID        string    `json:"id"`
	PublicKey string    `json:"public_key"`
	Harness   string    `json:"harness"`
	CADigest  string    `json:"ca_sha256"`
	Source    string    `json:"source"`
	CreatedAt time.Time `json:"created_at"`
	ExpiresAt time.Time `json:"expires_at"`
	Approval  *Approval `json:"approval,omitempty"`
}

// Code gives the confirmation code under name for a stored request with a validated public key.
func (r Request) Code(name string) string {
	key, err := DecodeKey(r.PublicKey)
	if err != nil {
		return ""
	}
	return ConfirmationCode(key, r.CADigest, name)
}

// Approval holds the gateway's ephemeral public key and the sealed credential.
type Approval struct {
	PublicKey string        `json:"public_key"`
	Record    invite.Record `json:"record"`
}

// ValidRequestID reports whether id has the canonical request ID format.
func ValidRequestID(id string) bool { return validID(id) }

// Start creates a request or returns the original for a repeat. The source is the socket peer.
func Start(dir string, req StartRequest, caDigest string, peer netip.AddrPort, now time.Time) (Request, error) {
	key, err := DecodeKey(req.PublicKey)
	if err != nil {
		return Request{}, err
	}
	var request Request
	err = transact(dir, now, func(store *store) error {
		id := RequestID(key)
		if previous, ok := store.requests[id]; ok {
			if previous.Harness != req.Harness || previous.CADigest != caDigest {
				return ErrConflict
			}
			request = previous
			return nil
		}
		source := SourceIP(peer)
		count, fromSource := 0, 0
		for _, r := range store.requests {
			if r.Approval == nil && r.CADigest == caDigest {
				count++
				storedPeer, _ := netip.ParseAddrPort(r.Source)
				if SourceIP(storedPeer) == source {
					fromSource++
				}
			}
		}
		if fromSource >= MaxPendingPerSource {
			return ErrSourceFull
		}
		if count >= MaxPending {
			return ErrFull
		}
		stamp := now.UTC().Truncate(time.Second)
		request = Request{ID: id, PublicKey: req.PublicKey, Harness: req.Harness, CADigest: caDigest,
			Source: sourceAddress(peer), CreatedAt: stamp, ExpiresAt: stamp.Add(Lifetime)}
		return store.write(request)
	})
	return request, err
}

// SourceIP groups socket peers by IPv4 address or IPv6 /64, ignoring ports and zones.
// IPv4-mapped peers share the group of the corresponding IPv4 address.
// An unparseable peer belongs to a single unknown-source group.
func SourceIP(peer netip.AddrPort) netip.Addr {
	source := peer.Addr().WithZone("").Unmap()
	if source.Is6() {
		return netip.PrefixFrom(source, 64).Masked().Addr()
	}
	return source
}

func sourceAddress(peer netip.AddrPort) string {
	if !peer.IsValid() {
		return "unknown"
	}
	return netip.AddrPortFrom(peer.Addr().WithZone(""), peer.Port()).String()
}

// Find collects the current request or its approval without consuming it.
func Find(dir, id, caDigest string, now time.Time) (Request, error) {
	var request Request
	err := transact(dir, now, func(store *store) error {
		var ok bool
		request, ok = store.requests[id]
		if !ok || request.CADigest != caDigest {
			return ErrMissing
		}
		return nil
	})
	return request, err
}

// List returns the still-pending requests for the configured CA.
func List(dir, caDigest string, now time.Time) ([]Request, error) {
	var pending []Request
	err := transact(dir, now, func(store *store) error {
		for _, request := range store.requests {
			if request.Approval == nil && request.CADigest == caDigest {
				pending = append(pending, request)
			}
		}
		return nil
	})
	slices.SortFunc(pending, func(a, b Request) int {
		if cmp := a.CreatedAt.Compare(b.CreatedAt); cmp != 0 {
			return cmp
		}
		return strings.Compare(a.ID, b.ID)
	})
	return pending, err
}

// Deny removes the pending request selected by the operator.
func Deny(dir string, request Request, now time.Time) error {
	return changePending(dir, request, now, func(store *store) error {
		return store.remove(request.ID)
	})
}

// Publish holds collectors out while commit runs and while it rolls back a failed commit.
// commit may use the already-locked directory, and must do only local filesystem work.
func Publish(dir string, request Request, approval Approval, clock func() time.Time, commit func(*os.File) error) error {
	return changePending(dir, request, clock(), func(store *store) error {
		if request.ExpiresAt.Sub(clock()) < ApprovalWindow {
			return ErrTooLate
		}
		approved := request
		approved.Approval = &approval
		if err := store.write(approved); err != nil {
			return err
		}
		if err := commit(store.directory); err != nil {
			if restoreErr := store.write(request); restoreErr != nil {
				return errors.Join(err, restoreErr, store.remove(request.ID))
			}
			return err
		}
		return nil
	})
}

// Withdraw removes an uncommitted approval if it still matches this issuance.
func Withdraw(dir string, request Request, approval Approval, now time.Time) error {
	return transact(dir, now, func(store *store) error {
		current, ok := store.requests[request.ID]
		if !ok || current.Approval == nil || *current.Approval != approval {
			return nil
		}
		current.Approval = nil
		if current != request {
			return nil
		}
		return store.remove(request.ID)
	})
}

func changePending(dir string, request Request, now time.Time, change func(*store) error) error {
	return transact(dir, now, func(store *store) error {
		if current, ok := store.requests[request.ID]; !ok || current != request || current.Approval != nil {
			return ErrMissing
		}
		return change(store)
	})
}

type store struct {
	root      *os.Root
	directory *os.File
	requests  map[string]Request
}

func (s *store) remove(id string) error {
	if err := s.root.Remove(id + recordSuffix); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	return s.directory.Sync()
}

// The directory lock serialises short filesystem transactions across the service and operator.
// Cairn calls and gateway reloads run outside it.
func transact(dir string, now time.Time, fn func(*store) error) error {
	if !filepath.IsAbs(dir) {
		return errors.New("logins_dir must be absolute")
	}
	before, err := os.Lstat(dir)
	if err != nil || !before.IsDir() || before.Mode().Perm()&0077 != 0 {
		return errors.New("logins_dir must be an existing directory with mode 0700")
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		return err
	}
	defer root.Close()
	directory, err := root.Open(".")
	if err != nil {
		return err
	}
	defer directory.Close()
	info, err := directory.Stat()
	if err != nil || !os.SameFile(before, info) || info.Mode().Perm()&0077 != 0 {
		return errors.New("cannot use logins_dir")
	}
	if err := lockStore(directory, 30*time.Second); err != nil {
		return err
	}
	if err := root.Remove(tempRecord); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	names, err := directory.Readdirnames(-1)
	if err != nil {
		return err
	}
	requests := make(map[string]Request)
	for _, name := range names {
		id, ok := strings.CutSuffix(name, recordSuffix)
		if !ok || !validID(id) {
			continue
		}
		request, err := read(root, name)
		if err != nil || request.ID != id {
			return errors.New("invalid Garden login request file")
		}
		if !now.Before(request.ExpiresAt) {
			if err := root.Remove(name); err != nil {
				return err
			}
		} else {
			requests[id] = request
		}
	}
	return fn(&store{root: root, directory: directory, requests: requests})
}

func lockStore(directory *os.File, wait time.Duration) error {
	deadline := time.Now().Add(wait)
	for {
		err := syscall.Flock(int(directory.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
		if !errors.Is(err, syscall.EWOULDBLOCK) {
			return err
		}
		remaining := time.Until(deadline)
		if remaining <= 0 {
			return errors.New("another Garden process holds the login directory lock; try again")
		}
		time.Sleep(min(50*time.Millisecond, remaining))
	}
}

func read(root *os.Root, name string) (Request, error) {
	f, err := root.OpenFile(name, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return Request{}, err
	}
	defer f.Close()
	info, err := f.Stat()
	const maxBytes = 16 * 1024
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 || info.Size() > maxBytes {
		return Request{}, errors.New("invalid Garden login request file")
	}
	data, err := io.ReadAll(io.LimitReader(f, maxBytes+1))
	if err != nil || len(data) > maxBytes {
		return Request{}, errors.New("invalid Garden login request file")
	}
	var request Request
	if err := json.Unmarshal(data, &request); err != nil || !request.valid() {
		return Request{}, errors.New("invalid Garden login request file")
	}
	return request, nil
}

func (r Request) valid() bool {
	key, err := DecodeKey(r.PublicKey)
	if err != nil || RequestID(key) != r.ID || !validID(r.CADigest) || !slices.Contains(invite.Harnesses, r.Harness) ||
		r.CreatedAt.IsZero() || !r.ExpiresAt.Equal(r.CreatedAt.Add(Lifetime)) {
		return false
	}
	peer, _ := netip.ParseAddrPort(r.Source)
	if r.Source != sourceAddress(peer) {
		return false
	}
	if r.Approval != nil {
		if _, err := DecodeKey(r.Approval.PublicKey); err != nil {
			return false
		}
		record := r.Approval.Record
		expires, err := time.Parse(time.RFC3339, record.ExpiresAt)
		if err != nil || !r.ExpiresAt.Equal(expires) || record.Harness != r.Harness || !invite.ValidName(record.Name) {
			return false
		}
	}
	return true
}

func (s *store) write(request Request) error {
	data, err := json.Marshal(request)
	if err != nil {
		return err
	}
	f, err := s.root.OpenFile(tempRecord, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return err
	}
	defer s.root.Remove(tempRecord)
	info, err := s.directory.Stat()
	if err == nil {
		owner := info.Sys().(*syscall.Stat_t)
		if int(owner.Uid) != os.Geteuid() {
			err = f.Chown(int(owner.Uid), int(owner.Gid))
		}
	}
	if err == nil {
		err = f.Chmod(0600)
	}
	if err == nil {
		_, err = f.Write(append(data, '\n'))
	}
	if err == nil {
		err = f.Sync()
	}
	if closeErr := f.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	name := request.ID + recordSuffix
	if err := s.root.Rename(tempRecord, name); err != nil {
		return err
	}
	if err := s.directory.Sync(); err != nil {
		return errors.Join(err, s.root.Remove(name))
	}
	return nil
}
