package attention

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/google/uuid"
	"github.com/veridian69/cairn/garden/internal/garden"
)

// copiedHomes is a Garden home for bob and a real gateway that its sessions connect to.
type copiedHomes struct {
	t        *testing.T
	db       *sql.DB
	endpoint string
	original string
}

func newCopiedHomes(t *testing.T) *copiedHomes {
	t.Helper()
	endpoint, scope, db := centralGarden(t)
	h := &copiedHomes{t: t, db: db, endpoint: endpoint, original: filepath.Join(t.TempDir(), "garden")}
	config, err := json.Marshal(HomeConfig{GardenEndpoint: endpoint, InstanceID: e2eInstance, Scope: scope, Classification: "internal", Defaults: map[string]string{"claude": "bob"}})
	if err != nil {
		t.Fatal(err)
	}
	writeHome(t, h.original, string(config))
	for _, dir := range []string{"identities", "run"} {
		if err := os.MkdirAll(filepath.Join(h.original, dir), 0700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(h.original, "identities", "bob.token"), []byte("bob-token\n"), 0600); err != nil {
		t.Fatal(err)
	}
	return h
}

// copy makes a full copy of the original home, as a person would.
func (h *copiedHomes) copy() string {
	h.t.Helper()
	dir := filepath.Join(h.t.TempDir(), "garden")
	if out, err := exec.Command("cp", "-a", h.original, dir).CombinedOutput(); err != nil {
		h.t.Fatalf("cp -a: %v: %s", err, out)
	}
	return dir
}

// open starts a harness session on one home, as `garden connect` does.
func (h *copiedHomes) open(dir string) *HarnessSession {
	h.t.Helper()
	h.t.Setenv("GARDEN_HOME", dir)
	session := OpenHarness(context.Background(), "claude", "")
	h.t.Cleanup(session.Close)
	return session
}

func (h *copiedHomes) connected(dir string) *HarnessSession {
	h.t.Helper()
	session := h.open(dir)
	if session.Remote == nil {
		h.t.Fatalf("session on %s did not connect: %s", filepath.Base(filepath.Dir(dir)), session.Instructions)
	}
	return session
}

func (h *copiedHomes) refused(dir string) {
	h.t.Helper()
	session := h.open(dir)
	if session.Remote != nil {
		h.t.Fatal("a second home connected under an identity that is in use")
	}
	if want := "bob is already in use by another session or machine; set GARDEN_IDENTITY=<name>"; !strings.Contains(session.Instructions, want) {
		h.t.Fatalf("second home is told %q, want %q", session.Instructions, want)
	}
}

// expire lets the lease run out, as two minutes without a session do.
func (h *copiedHomes) expire() {
	h.t.Helper()
	if _, err := h.db.Exec("UPDATE garden_inbox SET lease_until=0"); err != nil {
		h.t.Fatal(err)
	}
}

// oldClient leaves the home and the gateway as a client from before the binding does: a record
// that holds a UUID alone, and a live lease under that UUID.
func (h *copiedHomes) oldClient() string {
	h.t.Helper()
	id := uuid.NewString()
	if err := os.WriteFile(h.record(h.original), []byte(id), 0600); err != nil {
		h.t.Fatal(err)
	}
	h.heartbeat(id)
	return id
}

// heartbeat takes the lease as a client from before the binding does, under a UUID as it stands.
func (h *copiedHomes) heartbeat(id string) {
	h.t.Helper()
	client := h.dial()
	defer client.Close()
	if _, err := client.Heartbeat(context.Background(), garden.HeartbeatArgs{ConsumerID: id}); err != nil {
		h.t.Fatal(err)
	}
}

func (h *copiedHomes) dial() *garden.Client {
	h.t.Helper()
	client, err := garden.Dial(context.Background(), garden.ClientConfig{Endpoint: h.endpoint, Token: "bob-token"})
	if err != nil {
		h.t.Fatal(err)
	}
	return client
}

func (h *copiedHomes) record(dir string) string { return filepath.Join(dir, "run", "bob.consumer") }

func TestCopiedHomeIsAnotherSession(t *testing.T) {
	h := newCopiedHomes(t)
	first := h.connected(h.original)
	duplicate := h.copy()
	h.refused(duplicate)
	if _, err := first.Tools.Call(context.Background(), "read_messages", json.RawMessage(`{}`)); err != nil {
		t.Fatalf("the original session cannot read after the copy was refused: %v", err)
	}

	// A restart on the original home resumes its own live lease at once; the copy still cannot.
	id := first.ConsumerID
	first.Close()
	h.refused(duplicate)
	again := h.connected(h.original)
	if again.ConsumerID != id {
		t.Fatalf("restart presented %s, want %s", again.ConsumerID, id)
	}
}

func TestCopiedHomeTakesOverOnlyAnExpiredLease(t *testing.T) {
	ctx := context.Background()
	h := newCopiedHomes(t)
	alice, err := garden.Dial(ctx, garden.ClientConfig{Endpoint: h.endpoint, Token: "alice-token"})
	if err != nil {
		t.Fatal(err)
	}
	defer alice.Close()
	first := h.connected(h.original)
	if _, err := alice.Send(ctx, garden.SendArgs{Content: "waiting", Recipients: []string{"bob"}}); err != nil {
		t.Fatal(err)
	}
	first.Remote.markDeliverable()
	lost, err := first.Remote.Poll(ctx, first.ConsumerID)
	if err != nil || lost == nil {
		t.Fatalf("original's poll = %+v, %v", lost, err)
	}

	duplicate := h.copy()
	h.expire()
	second := h.connected(duplicate)
	if second.ConsumerID == first.ConsumerID {
		t.Fatal("the copy presents the original's consumer")
	}
	// The unacknowledged message goes to the new holder, and the original becomes status-only.
	second.Remote.markDeliverable()
	pending, err := second.Remote.Poll(ctx, second.ConsumerID)
	if err != nil || pending == nil || !strings.Contains(string(pending.Event.Payload), "waiting") {
		t.Fatalf("copy's poll = %+v, %v; want the waiting message", pending, err)
	}
	if err := first.Remote.Ack(ctx, first.ConsumerID, lost.Receipt); err == nil {
		t.Fatal("the original acknowledged a message that the copy holds")
	}
	if _, err := first.Tools.Call(ctx, "read_messages", json.RawMessage(`{}`)); err == nil || !strings.Contains(err.Error(), "taken over") {
		t.Fatalf("original's read after the takeover = %v", err)
	}
	if err := second.Remote.Ack(ctx, second.ConsumerID, pending.Receipt); err != nil {
		t.Fatal(err)
	}
}

func TestUpgradeResumesTheOldLeaseAndACopyMadeAfterItDoesNot(t *testing.T) {
	h := newCopiedHomes(t)
	old := h.oldClient()
	first := h.connected(h.original)
	if first.ConsumerID != old {
		t.Fatalf("upgraded session presents %s, want the live lease's consumer %s", first.ConsumerID, old)
	}
	duplicate := h.copy()
	h.refused(duplicate)

	// A quick restart still resumes the old consumer. Once its lease is gone, so is its use.
	first.Close()
	second := h.connected(h.original)
	if second.ConsumerID != old {
		t.Fatalf("restart presents %s, want %s", second.ConsumerID, old)
	}
	second.Close()
	h.expire()
	third := h.connected(h.original)
	if third.ConsumerID == old {
		t.Fatal("the unbound consumer outlives its lease")
	}
	h.refused(duplicate)
}

// Nothing tells an unbound record from its copy, so a copy made before the upgrade can still share
// the old lease while that is live. After it, the two homes are two sessions.
func TestCopyMadeBeforeTheUpgradeSharesOnlyTheOldLease(t *testing.T) {
	h := newCopiedHomes(t)
	old := h.oldClient()
	duplicate := h.copy()
	first, second := h.connected(h.original), h.connected(duplicate)
	if first.ConsumerID != old || second.ConsumerID != old {
		t.Fatalf("consumers = %s and %s, want the documented collision on %s", first.ConsumerID, second.ConsumerID, old)
	}
	first.Close()
	second.Close()
	h.expire()
	third := h.connected(h.original)
	h.refused(duplicate)
	third.Close()
	h.expire()
	h.connected(duplicate)
	h.refused(h.original)
}

// A pre-upgrade copy that is still on the old client takes leases under the old UUID for as long as
// it is used. A home that has held the lease under its own consumer never joins such a lease.
func TestBoundHomeDoesNotJoinALeaseUnderTheOldUUID(t *testing.T) {
	h := newCopiedHomes(t)
	old := h.oldClient()
	h.expire()
	first := h.connected(h.original)
	if first.ConsumerID == old {
		t.Fatal("the upgraded home took a new lease under the old UUID")
	}
	first.Close()
	h.expire()
	h.heartbeat(old)
	h.refused(h.original)
}

// A start that bound the record and crashed before its first heartbeat has not lost the old lease.
func TestCrashAfterBindingStillResumesTheOldLease(t *testing.T) {
	h := newCopiedHomes(t)
	old := h.oldClient()
	claim, err := (Home{Dir: h.original}).ClaimIdentity("bob")
	if err != nil {
		t.Fatal(err)
	}
	if _, former, err := claim.ConsumerID(); err != nil || former != old {
		t.Fatalf("former = %q, %v; want %s", former, err, old)
	}
	_ = claim.Close()
	if session := h.connected(h.original); session.ConsumerID != old {
		t.Fatalf("session after the crash presents %s, want %s", session.ConsumerID, old)
	}
}

// Resuming is not taking: the inbox names another session whose lease has only expired, for
// example on a sleeping machine.
func TestResumeDoesNotTakeAnotherSessionsExpiredLease(t *testing.T) {
	h := newCopiedHomes(t)
	other := uuid.NewString()
	h.heartbeat(other)
	h.expire()
	client := h.dial()
	defer client.Close()
	r := &Remote{api: client, harness: true, nudge: make(chan struct{}, 1)}
	if err := r.resumeLease(context.Background(), uuid.NewString()); !errors.Is(err, ErrBusy) || r.isHeld() {
		t.Fatalf("resume over another session's expired lease = %v, held %v; want ErrBusy", err, r.isHeld())
	}
	var consumer string
	if err := h.db.QueryRow("SELECT consumer FROM garden_inbox WHERE name='bob'").Scan(&consumer); err != nil || consumer != other {
		t.Fatalf("inbox names %q, %v; want %s", consumer, err, other)
	}
}

// A client from before the binding reads the record as one UUID and replaces anything else, so it
// starts a consumer of its own. The next client that knows the binding resumes that lease.
func TestOlderClientReplacesABoundRecordAndTheUpgradeResumesIt(t *testing.T) {
	h := newCopiedHomes(t)
	h.connected(h.original).Close()
	raw, err := os.ReadFile(h.record(h.original))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := uuid.Parse(strings.TrimSpace(string(raw))); err == nil {
		t.Fatal("an older client takes the bound record for its own consumer")
	}
	h.expire()
	old := h.oldClient()
	if again := h.connected(h.original); again.ConsumerID != old {
		t.Fatalf("session after the second upgrade presents %s, want %s", again.ConsumerID, old)
	}
}
