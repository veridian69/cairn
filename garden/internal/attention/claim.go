package attention

import (
	"errors"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"

	"github.com/google/uuid"
)

// ErrIdentityClaimed reports that another live session holds the identity.
var ErrIdentityClaimed = errors.New("identity is already claimed")

// Claim is an exclusive local lease on one Garden identity. The kernel drops
// the flock when the process exits, so a crash cannot leave a stale claim.
type Claim struct {
	file *os.File
	// home is the Garden home that the claim is in.
	home string
	// consumerFile is run/<identity>.consumer, the gateway consumer record for this identity.
	consumerFile string
	// key is the record's key while the record still names a former consumer.
	key uuid.UUID
}

// ClaimIdentity takes a non-blocking exclusive flock on run/<identity>.lock.
// It never waits and never takes over an existing claim.
func (h Home) ClaimIdentity(identity string) (*Claim, error) {
	if !participantName.MatchString(identity) {
		return nil, errInvalidIdentity
	}
	run := filepath.Join(h.Dir, "run")
	if err := os.MkdirAll(run, 0700); err != nil {
		return nil, errors.New("cannot create the Garden run directory")
	}
	info, err := os.Lstat(run)
	if err != nil || !info.IsDir() || info.Mode().Perm()&0077 != 0 {
		return nil, errors.New("the Garden run directory must be a private directory")
	}
	// O_NOFOLLOW makes a planted symlink fail to open rather than redirect the lock.
	file, err := os.OpenFile(filepath.Join(run, identity+".lock"), os.O_RDWR|os.O_CREATE|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return nil, errors.New("cannot open the identity claim file")
	}
	info, err = file.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 {
		_ = file.Close()
		return nil, errors.New("the identity claim file must be a private regular file")
	}
	if err := syscall.Flock(int(file.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		_ = file.Close()
		if errors.Is(err, syscall.EWOULDBLOCK) || errors.Is(err, syscall.EAGAIN) {
			return nil, ErrIdentityClaimed
		}
		return nil, errors.New("cannot lock the identity claim file")
	}
	// The holder's PID lets a sibling Codex core ask it to yield (see CodexCore). It is advisory:
	// a reader checks the process before signalling it, and the flock alone decides the claim.
	if file.Truncate(0) != nil {
		_ = file.Close()
		return nil, errors.New("cannot write the identity claim file")
	}
	if _, err := file.WriteAt([]byte(strconv.Itoa(os.Getpid())), 0); err != nil {
		_ = file.Close()
		return nil, errors.New("cannot write the identity claim file")
	}
	return &Claim{file: file, home: h.Dir, consumerFile: filepath.Join(run, identity+".consumer")}, nil
}

// ClaimHolder returns the PID the current or last holder of the identity recorded. The process
// may have exited or the record may be stale, so the caller must check the process itself.
func (h Home) ClaimHolder(identity string) (int, bool) {
	if !participantName.MatchString(identity) {
		return 0, false
	}
	file, err := os.OpenFile(filepath.Join(h.Dir, "run", identity+".lock"), os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return 0, false
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 {
		return 0, false
	}
	raw, err := io.ReadAll(io.LimitReader(file, 16))
	if err != nil {
		return 0, false
	}
	pid, err := strconv.Atoi(strings.TrimSpace(string(raw)))
	if err != nil || pid <= 0 {
		return 0, false
	}
	return pid, true
}

// storedConsumer is what run/<identity>.consumer holds. There are three forms:
//
//   - "<former>", from a client before the binding: the UUID that it presented as it stands.
//   - "bound <key> <owner> <former>", after the upgrade of such a record. The home that presents
//     owner may resume a lease under former. Any other home, such as a copy, may not.
//   - "bound <key>", for good, once that home has held the lease under its own consumer. A new
//     record starts in this form.
//
// The key is never presented to the gateway. Bound forms end with a newline, so that a cut-off
// record is not taken for a whole one. An older client accepts only the first form and replaces
// the others with a UUID of its own, which the next upgrade then treats as former.
type storedConsumer struct {
	key           uuid.UUID
	owner, former string
}

func (r storedConsumer) String() string {
	if r.former == "" {
		return "bound " + r.key.String() + "\n"
	}
	return "bound " + r.key.String() + " " + r.owner + " " + r.former + "\n"
}

// ConsumerID returns the gateway consumer UUID that this identity presents from this host and
// home. It is derived from the key in the record and from the binding, so a restart presents the
// same consumer and renews its own lease at once, while a copy of the home at another path or on
// another host presents another one and is refused until the lease expires. Only the flock holder
// reaches this code, so there is one writer at a time.
//
// former is the UUID that clients from before the binding presented, while this home may still
// have a lease under it. The caller may resume that lease, must not take a new one, and calls
// ForgetFormer once it holds the lease under consumer. The record is written before either is
// presented, so a crash at any point leaves a record that can resume the lease.
//
// A record that is not a private regular file owned by this user, or is in none of the forms of
// storedConsumer, is removed and replaced. Removing a symlink removes the link, never its target.
func (c *Claim) ConsumerID() (consumer, former string, err error) {
	if c == nil || c.file == nil {
		return "", "", errors.New("no identity claim")
	}
	binding, err := homeBinding(c.home)
	if err != nil {
		return "", "", errors.New("cannot identify the Garden home")
	}
	record, ok := readConsumerRecord(c.consumerFile)
	if ok && record.key == uuid.Nil {
		// The old UUID is known to the gateway, so it must not become the key.
		record.key = uuid.New()
		record.owner = boundConsumer(record.key, binding)
		if writeConsumerRecord(c.consumerFile, record) != nil {
			// Without its key on disk the new consumer would be lost at the next start. The home
			// goes on as before the upgrade, and the next start tries again.
			return record.former, "", nil
		}
	}
	if ok {
		consumer = boundConsumer(record.key, binding)
		if record.former == "" || record.owner != consumer {
			return consumer, "", nil
		}
		c.key = record.key
		return consumer, record.former, nil
	}
	if err := os.Remove(c.consumerFile); err != nil && !errors.Is(err, os.ErrNotExist) {
		return "", "", errors.New("cannot replace the Garden consumer record")
	}
	record = storedConsumer{key: uuid.New()}
	if err := writeConsumerRecord(c.consumerFile, record); err != nil {
		return "", "", errors.New("cannot write the Garden consumer record")
	}
	return boundConsumer(record.key, binding), "", nil
}

// ForgetFormer removes the former consumer from the record, once this home holds the lease under
// its own. If that fails, the record stays as it was and the next start tries again.
func (c *Claim) ForgetFormer() {
	if c == nil || c.file == nil || c.key == uuid.Nil {
		return
	}
	if writeConsumerRecord(c.consumerFile, storedConsumer{key: c.key}) == nil {
		c.key = uuid.Nil
	}
}

// writeConsumerRecord replaces the record in one step, so that a crash leaves the old or the new
// one.
func writeConsumerRecord(path string, record storedConsumer) error {
	next := path + ".new"
	if err := os.Remove(next); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	// O_EXCL with O_NOFOLLOW refuses to follow anything that appears in the gap.
	file, err := os.OpenFile(next, os.O_WRONLY|os.O_CREATE|os.O_EXCL|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return err
	}
	_, err = file.WriteString(record.String())
	if err == nil {
		err = file.Sync()
	}
	if closeErr := file.Close(); err == nil {
		err = closeErr
	}
	if err == nil {
		err = os.Rename(next, path)
	}
	if err != nil {
		_ = os.Remove(next)
	}
	return err
}

// readConsumerRecord returns the record when it is a private regular file owned by this user in
// one of the forms of storedConsumer. A record from before the binding has no key.
func readConsumerRecord(path string) (storedConsumer, bool) {
	// O_NONBLOCK keeps a FIFO or device planted as the record from blocking the open; regular files ignore it.
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return storedConsumer{}, false
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 {
		return storedConsumer{}, false
	}
	if stat, ok := info.Sys().(*syscall.Stat_t); !ok || stat.Uid != uint32(os.Getuid()) {
		return storedConsumer{}, false
	}
	raw, err := io.ReadAll(io.LimitReader(file, 128))
	if err != nil {
		return storedConsumer{}, false
	}
	text := string(raw)
	if former := strings.TrimSpace(text); canonicalUUID(former) {
		return storedConsumer{former: former}, true
	}
	fields := strings.Fields(text)
	if len(fields) != 2 && len(fields) != 4 {
		return storedConsumer{}, false
	}
	for _, id := range fields[1:] {
		if !canonicalUUID(id) {
			return storedConsumer{}, false
		}
	}
	record := storedConsumer{key: uuid.MustParse(fields[1])}
	if len(fields) == 4 {
		record.owner, record.former = fields[2], fields[3]
	}
	return record, record.String() == text
}

func canonicalUUID(s string) bool {
	u, err := uuid.Parse(s)
	return err == nil && u != uuid.Nil && u.String() == s
}

// Close releases the claim. It is safe to call on a nil Claim.
func (c *Claim) Close() error {
	if c == nil || c.file == nil {
		return nil
	}
	_ = syscall.Flock(int(c.file.Fd()), syscall.LOCK_UN)
	err := c.file.Close()
	c.file = nil
	return err
}
