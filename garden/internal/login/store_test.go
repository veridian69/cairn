package login

import (
	"crypto/ecdh"
	"crypto/rand"
	"errors"
	"io/fs"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/veridian69/cairn/garden/internal/invite"
)

func TestLoginStoreLockTimesOut(t *testing.T) {
	dir := t.TempDir()
	held, err := os.Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer held.Close()
	if err := syscall.Flock(int(held.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		t.Fatal(err)
	}
	contender, err := os.Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer contender.Close()
	if err := lockStore(contender, 10*time.Millisecond); err == nil || !strings.Contains(err.Error(), "holds the login directory lock") {
		t.Fatalf("contended directory lock: %v", err)
	}
	if err := syscall.Flock(int(held.Fd()), syscall.LOCK_UN); err != nil {
		t.Fatal(err)
	}
	if err := lockStore(contender, 10*time.Millisecond); err != nil {
		t.Fatalf("released directory lock: %v", err)
	}
}

func TestSourceIP(t *testing.T) {
	for _, tc := range []struct{ peer, source string }{
		{"[2001:db8:0:1::1234]:1000", "2001:db8:0:1::"},
		{"[2001:db8:0:2::1234]:1000", "2001:db8:0:2::"},
		{"[fe80::1234%eth0]:2000", "fe80::"},
		{"[::ffff:192.0.2.1]:2000", "192.0.2.1"},
		{"192.0.2.1:1000", "192.0.2.1"},
	} {
		if got := SourceIP(netip.MustParseAddrPort(tc.peer)); got != netip.MustParseAddr(tc.source) {
			t.Errorf("SourceIP(%s) = %s, want %s", tc.peer, got, tc.source)
		}
	}
	if source := SourceIP(netip.AddrPort{}); source.IsValid() {
		t.Errorf("unknown peer returned a valid address: %s", source)
	}
}

func TestLoginQueueCountsOnlyRequestsListedForTheCurrentCA(t *testing.T) {
	dir := t.TempDir()
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	start := time.Now().UTC().Truncate(time.Second)
	oldCA, currentCA := strings.Repeat("ab", 32), strings.Repeat("cd", 32)
	fill := func(ca string, now time.Time) {
		t.Helper()
		for i := range MaxPending {
			key, err := ecdh.X25519().GenerateKey(rand.Reader)
			if err != nil {
				t.Fatal(err)
			}
			peer := netip.AddrPortFrom(netip.AddrFrom4([4]byte{192, 0, 2, byte(i/MaxPendingPerSource + 1)}), 1000)
			if _, err := Start(dir, StartRequest{PublicKey: EncodeKey(key.PublicKey()), Harness: "codex"}, ca, peer, now); err != nil {
				t.Fatalf("request %d of %d for CA %s: %v", i+1, MaxPending, ca, err)
			}
		}
	}
	fill(oldCA, start)
	rotated := start.Add(time.Minute)
	if pending, err := List(dir, currentCA, rotated); err != nil || len(pending) != 0 {
		t.Fatalf("new CA list includes old requests: %d, %v", len(pending), err)
	}
	fill(currentCA, rotated)
	if pending, err := List(dir, currentCA, start.Add(Lifetime)); err != nil || len(pending) != MaxPending {
		t.Fatalf("current CA list after old requests expire: %d, %v", len(pending), err)
	}
	if entries, err := os.ReadDir(dir); err != nil || len(entries) != MaxPending {
		t.Fatalf("old records survived normal pruning: %d, %v", len(entries), err)
	}
}

func TestLoginPublishRemovesApprovalIfPendingRestoreFails(t *testing.T) {
	dir := t.TempDir()
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	now := time.Now().UTC().Truncate(time.Second)
	key, err := ecdh.X25519().GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	digest := strings.Repeat("ab", 32)
	req, err := Start(dir, StartRequest{PublicKey: EncodeKey(key.PublicKey()), Harness: "codex"}, digest, netip.MustParseAddrPort("192.0.2.1:1000"), now)
	if err != nil {
		t.Fatal(err)
	}
	secret, err := invite.NewSecret()
	if err != nil {
		t.Fatal(err)
	}
	record, err := invite.SealLogin(secret, "cairn1.fixture", "alice", req.Harness, "principal", req.ExpiresAt)
	if err != nil {
		t.Fatal(err)
	}
	approval := Approval{PublicKey: EncodeKey(key.PublicKey()), Record: record}
	commitErr := errors.New("fixture commit failure")
	path := filepath.Join(dir, req.ID+recordSuffix)
	err = Publish(dir, req, approval, func() time.Time { return now }, func(*os.File) error {
		if _, err := os.Stat(path); err != nil {
			t.Fatal(err)
		}
		// The commit failed and the rollback cannot create its temporary file.
		if err := os.Mkdir(filepath.Join(dir, tempRecord), 0700); err != nil {
			t.Fatal(err)
		}
		return commitErr
	})
	if !errors.Is(err, commitErr) || !errors.Is(err, fs.ErrExist) {
		t.Fatalf("publication did not report both failures: %v", err)
	}
	if _, err := Find(dir, req.ID, digest, now); !errors.Is(err, ErrMissing) {
		t.Fatalf("a collector could see the staged approval before fallback cleanup: %v", err)
	}
}
