package attention

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"

	"github.com/google/uuid"
)

// consumerFor is what one process start does: claim the identity, read its consumer, release.
func consumerFor(t *testing.T, dir string) string {
	t.Helper()
	claim, err := (Home{Dir: dir}).ClaimIdentity("spike")
	if err != nil {
		t.Fatal(err)
	}
	defer claim.Close()
	id, _, err := claim.ConsumerID()
	if err != nil {
		t.Fatal(err)
	}
	return id
}

func consumerRecord(dir string) string {
	return filepath.Join(dir, "run", "spike.consumer")
}

func TestConsumerIDSurvivesRestartOnSameHome(t *testing.T) {
	dir := t.TempDir()
	first := consumerFor(t, dir)
	if u, err := uuid.Parse(first); err != nil || u.String() != first {
		t.Fatalf("consumer %q is not a canonical UUID", first)
	}
	info, err := os.Stat(consumerRecord(dir))
	if err != nil || info.Mode().Perm() != 0600 {
		t.Fatalf("consumer record = %v, %v; want a 0600 file", info, err)
	}
	if again := consumerFor(t, dir); again != first {
		t.Fatalf("restart presented %s, want the same consumer %s", again, first)
	}
}

func TestMalformedOrInsecureConsumerRecordIsReplaced(t *testing.T) {
	cases := map[string]func(t *testing.T, path string) string{
		"malformed": func(t *testing.T, path string) string {
			if err := os.WriteFile(path, []byte("not-a-uuid"), 0600); err != nil {
				t.Fatal(err)
			}
			return "not-a-uuid"
		},
		"FIFO": func(t *testing.T, path string) string {
			if err := syscall.Mkfifo(path, 0600); err != nil {
				t.Fatal(err)
			}
			return ""
		},
		"nil UUID": func(t *testing.T, path string) string {
			if err := os.WriteFile(path, []byte(uuid.Nil.String()), 0600); err != nil {
				t.Fatal(err)
			}
			return uuid.Nil.String()
		},
		"group readable": func(t *testing.T, path string) string {
			id := uuid.NewString()
			if err := os.WriteFile(path, []byte(id), 0644); err != nil {
				t.Fatal(err)
			}
			if err := os.Chmod(path, 0644); err != nil {
				t.Fatal(err)
			}
			return id
		},
		"symlink to a foreign file": func(t *testing.T, path string) string {
			target := filepath.Join(t.TempDir(), "elsewhere")
			if err := os.WriteFile(target, []byte("keep me"), 0600); err != nil {
				t.Fatal(err)
			}
			if err := os.Symlink(target, path); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() {
				if raw, err := os.ReadFile(target); err != nil || string(raw) != "keep me" {
					t.Errorf("symlink target was modified: %q, %v", raw, err)
				}
			})
			return target
		},
	}
	for name, plant := range cases {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			if err := os.MkdirAll(filepath.Join(dir, "run"), 0700); err != nil {
				t.Fatal(err)
			}
			bad := plant(t, consumerRecord(dir))
			id := consumerFor(t, dir)
			if id == bad || strings.Contains(bad, id) {
				t.Fatalf("bad record %q was kept", bad)
			}
			if u, err := uuid.Parse(id); err != nil || u == uuid.Nil {
				t.Fatalf("replacement %q is not a UUID", id)
			}
			info, err := os.Lstat(consumerRecord(dir))
			if err != nil || !info.Mode().IsRegular() || info.Mode().Perm() != 0600 {
				t.Fatalf("replacement record = %v, %v; want a private regular file", info, err)
			}
			if again := consumerFor(t, dir); again != id {
				t.Fatalf("replacement is not stable: %s then %s", id, again)
			}
		})
	}
}

func TestConsumerRecordIsOnlyReachableThroughTheClaim(t *testing.T) {
	var nilClaim *Claim
	if _, _, err := nilClaim.ConsumerID(); err == nil {
		t.Fatal("consumer read without a claim")
	}
	dir := t.TempDir()
	claim, err := (Home{Dir: dir}).ClaimIdentity("spike")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := (Home{Dir: dir}).ClaimIdentity("spike"); !errors.Is(err, ErrIdentityClaimed) {
		t.Fatalf("second claim = %v, want ErrIdentityClaimed", err)
	}
	_ = claim.Close()
}

func TestRestartRenewsOwnLeaseAndOtherHomeIsRefused(t *testing.T) {
	ctx := context.Background()
	f, _ := harnessRemote(t, "heartbeat")
	home := t.TempDir()
	other := t.TempDir()

	// First start on this machine takes the lease.
	first := &Remote{api: f, profile: Profile{Participant: "spike"}, harness: true, consumer: consumerFor(t, home), nudge: make(chan struct{}, 1)}
	if err := first.takeLease(ctx); err != nil {
		t.Fatal(err)
	}

	// Another home on another machine is refused while that lease is live.
	elsewhere := &Remote{api: f, profile: Profile{Participant: "spike"}, harness: true, consumer: consumerFor(t, other), nudge: make(chan struct{}, 1)}
	if err := elsewhere.takeLease(ctx); !errors.Is(err, ErrBusy) {
		t.Fatalf("other home lease = %v, want ErrBusy while the lease is live", err)
	}

	// Restarting on the same home, with the first process gone, renews the lease at once.
	restarted := &Remote{api: f, profile: Profile{Participant: "spike"}, harness: true, consumer: consumerFor(t, home), nudge: make(chan struct{}, 1)}
	if err := restarted.takeLease(ctx); err != nil {
		t.Fatalf("restart on the same home refused: %v", err)
	}
	if !restarted.isHeld() {
		t.Fatal("restart did not hold the lease")
	}
}

// onHost makes the following starts run on a host with this machine-id file.
func onHost(t *testing.T, content string) {
	t.Helper()
	previous := machineIDFile
	t.Cleanup(func() { machineIDFile = previous })
	machineIDFile = filepath.Join(t.TempDir(), "machine-id")
	if content == "" {
		return
	}
	if err := os.WriteFile(machineIDFile, []byte(content), 0444); err != nil {
		t.Fatal(err)
	}
}

const hostA, hostB = "0123456789abcdef0123456789abcdef\n", "fedcba9876543210fedcba9876543210\n"

func TestSharedHomeIsOneSessionPerHost(t *testing.T) {
	dir := t.TempDir()
	onHost(t, hostA)
	a := consumerFor(t, dir)
	record, err := os.ReadFile(consumerRecord(dir))
	if err != nil {
		t.Fatal(err)
	}
	onHost(t, hostB)
	b := consumerFor(t, dir)
	if b == a {
		t.Fatal("two hosts present the same consumer")
	}
	if again := consumerFor(t, dir); again != b {
		t.Fatalf("second host's restart presents %s, want %s", again, b)
	}
	if now, err := os.ReadFile(consumerRecord(dir)); err != nil || string(now) != string(record) {
		t.Fatalf("second host changed the record: %v", err)
	}
	onHost(t, hostA)
	if again := consumerFor(t, dir); again != a {
		t.Fatalf("first host's restart presents %s, want %s", again, a)
	}
}

func TestHostWithoutASettledMachineIDIsStable(t *testing.T) {
	dir := t.TempDir()
	onHost(t, "")
	id := consumerFor(t, dir)
	for _, content := range []string{"", "\n", "uninitialized\n"} {
		onHost(t, content)
		if again := consumerFor(t, dir); again != id {
			t.Fatalf("machine-id %q: consumer %s, want %s", content, again, id)
		}
	}
}

func TestConsumerFollowsTheResolvedHome(t *testing.T) {
	parent := t.TempDir()
	home, link := filepath.Join(parent, "home"), filepath.Join(parent, "link")
	if err := os.Mkdir(home, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(home, link); err != nil {
		t.Fatal(err)
	}
	id := consumerFor(t, home)
	if again := consumerFor(t, link); again != id {
		t.Fatalf("home through a symlink presents %s, want %s", again, id)
	}
	// A moved home is a new session, and moving it back restores the old one.
	moved := filepath.Join(parent, "moved")
	if err := os.Rename(home, moved); err != nil {
		t.Fatal(err)
	}
	if other := consumerFor(t, moved); other == id {
		t.Fatal("a moved home presents the consumer of its old path")
	}
	if err := os.Rename(moved, home); err != nil {
		t.Fatal(err)
	}
	if again := consumerFor(t, home); again != id {
		t.Fatalf("home moved back presents %s, want %s", again, id)
	}
}

// A cloned machine, or a container with the same machine ID or none, has the same binding. A copy
// there is the same session, by design, until its run directory is removed.
func TestCloneIsAnotherSessionOnceItsRunDirectoryIsRemoved(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "home")
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	id := consumerFor(t, dir)
	raw, err := os.ReadFile(consumerRecord(dir))
	if err != nil {
		t.Fatal(err)
	}
	// The home is replaced at its path, which also gives it another inode.
	if err := os.Rename(dir, dir+".old"); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(dir, "run"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(consumerRecord(dir), raw, 0600); err != nil {
		t.Fatal(err)
	}
	if again := consumerFor(t, dir); again != id {
		t.Fatalf("home restored in place presents %s, want %s", again, id)
	}
	if err := os.RemoveAll(filepath.Join(dir, "run")); err != nil {
		t.Fatal(err)
	}
	if other := consumerFor(t, dir); other == id {
		t.Fatal("clone without its run directory still presents the original's consumer")
	}
}

func TestConsumerRecordHoldsNothingOfTheBinding(t *testing.T) {
	dir := t.TempDir()
	onHost(t, hostA)
	id := consumerFor(t, dir)
	raw, err := os.ReadFile(consumerRecord(dir))
	if err != nil {
		t.Fatal(err)
	}
	for _, secret := range []string{strings.TrimSpace(hostA), dir, id} {
		if strings.Contains(string(raw), secret) {
			t.Fatal("record names the host, the home or the consumer")
		}
	}
}

// unboundHome is a home that a client from before the binding left behind.
func unboundHome(t *testing.T) (dir, old string) {
	t.Helper()
	dir, old = t.TempDir(), uuid.NewString()
	if err := os.MkdirAll(filepath.Join(dir, "run"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(consumerRecord(dir), []byte(old), 0600); err != nil {
		t.Fatal(err)
	}
	return dir, old
}

// claimed runs one process start up to the point where it presents its consumer.
func claimed(t *testing.T, dir string) (claim *Claim, consumer, former string) {
	t.Helper()
	claim, err := (Home{Dir: dir}).ClaimIdentity("spike")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = claim.Close() })
	consumer, former, err = claim.ConsumerID()
	if err != nil {
		t.Fatal(err)
	}
	return claim, consumer, former
}

// The gateway knows the old UUID, so a consumer derived with it would let the gateway test guesses
// of the path and the machine ID.
func TestUpgradeDoesNotKeyTheConsumerWithTheOldUUID(t *testing.T) {
	dir, old := unboundHome(t)
	claim, id, former := claimed(t, dir)
	_ = claim.Close()
	if former != old {
		t.Fatalf("former = %q, want %s", former, old)
	}
	binding, err := homeBinding(dir)
	if err != nil {
		t.Fatal(err)
	}
	if id == boundConsumer(uuid.MustParse(old), binding) {
		t.Fatal("the old UUID is the key")
	}
	if err := os.WriteFile(consumerRecord(dir), []byte(old), 0600); err != nil {
		t.Fatal(err)
	}
	if again := consumerFor(t, dir); again == id {
		t.Fatal("two upgrades of one record derive the same consumer, so the key is not random")
	}
}

// A start that ends before it holds the lease keeps the old UUID, however often it happens. The
// lease under the new consumer removes it for good.
func TestFormerConsumerIsKeptUntilForgotten(t *testing.T) {
	dir, old := unboundHome(t)
	var id string
	for range 3 {
		claim, consumer, former := claimed(t, dir)
		_ = claim.Close()
		if former != old || (id != "" && consumer != id) {
			t.Fatalf("start presents %s with former %q, want %s with %s", consumer, former, id, old)
		}
		id = consumer
	}
	claim, _, _ := claimed(t, dir)
	claim.ForgetFormer()
	_ = claim.Close()
	raw, err := os.ReadFile(consumerRecord(dir))
	if err != nil || strings.Contains(string(raw), old) {
		t.Fatalf("record after the first own lease = %q, %v; want no old UUID", raw, err)
	}
	if _, consumer, former := claimed(t, dir); consumer != id || former != "" {
		t.Fatalf("next start presents %s with former %q, want %s with none", consumer, former, id)
	}
}

// A cut-off record must not pass for a whole one. In particular its key must not be taken for the
// UUID of an old client, because that is presented to the gateway.
func TestCutOffBoundRecordIsReplaced(t *testing.T) {
	key, owner, former := uuid.New(), uuid.NewString(), uuid.NewString()
	for _, record := range []storedConsumer{{key: key}, {key: key, owner: owner, former: former}} {
		whole := record.String()
		for n := range len(whole) {
			dir, _ := unboundHome(t)
			if err := os.WriteFile(consumerRecord(dir), []byte(whole[:n]), 0600); err != nil {
				t.Fatal(err)
			}
			claim, _, resumes := claimed(t, dir)
			_ = claim.Close()
			raw, err := os.ReadFile(consumerRecord(dir))
			if err != nil || resumes != "" || strings.Contains(string(raw), key.String()) {
				t.Fatalf("record cut off at %d gives former %q and record %q, %v; want a new record", n, resumes, raw, err)
			}
		}
	}
}

// If an unbound record cannot be bound, the home goes on as before the upgrade: a consumer whose
// key is not on disk would lock the next start out.
func TestUnboundRecordThatCannotBeBoundStillServes(t *testing.T) {
	dir, old := unboundHome(t)
	// A directory with content in the way of the replacement fails for root as well.
	blocked := consumerRecord(dir) + ".new"
	if err := os.MkdirAll(filepath.Join(blocked, "x"), 0700); err != nil {
		t.Fatal(err)
	}
	for range 2 {
		claim, id, former := claimed(t, dir)
		_ = claim.Close()
		if id != old || former != "" {
			t.Fatalf("consumer = %q, former %q; want %s alone", id, former, old)
		}
	}
	if err := os.RemoveAll(blocked); err != nil {
		t.Fatal(err)
	}
	if _, id, former := claimed(t, dir); id == old || former != old {
		t.Fatalf("consumer = %q, former %q; want the record bound at the next start", id, former)
	}
}
