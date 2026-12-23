package garden

import (
	"crypto/ecdh"
	"crypto/rand"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"os"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/veridian69/cairn/garden/internal/invite"
	"github.com/veridian69/cairn/garden/internal/login"
)

func loginGatewayFixture(t *testing.T) *Server {
	t.Helper()
	dir := t.TempDir()
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	return &Server{
		cfg:           Config{PublicEndpoint: "https://garden.test/mcp", LoginsDir: dir},
		loginCADigest: strings.Repeat("ab", 32),
		now:           time.Now,
	}
}

func loginRequest(t *testing.T, harness string) login.StartRequest {
	t.Helper()
	key, err := ecdh.X25519().GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	return login.StartRequest{Protocol: login.Protocol, PublicKey: login.EncodeKey(key.PublicKey()), Harness: harness}
}

func postLogin(s *Server, path string, body any, change func(*http.Request)) enrolReply {
	var raw string
	if text, ok := body.(string); ok {
		raw = text
	} else {
		data, _ := json.Marshal(body)
		raw = string(data)
	}
	req := httptest.NewRequest(http.MethodPost, "https://garden.test"+path, strings.NewReader(raw))
	req.Header.Set("Content-Type", "application/json")
	if change != nil {
		change(req)
	}
	reply := httptest.NewRecorder()
	s.Handler().ServeHTTP(reply, req)
	return enrolReply{status: reply.Code, header: reply.Header(), body: reply.Body.Bytes()}
}

func requireLoginStarted(t *testing.T, s *Server, req login.StartRequest) login.StartResponse {
	t.Helper()
	return requireLoginStartedFrom(t, s, req, nil)
}

func requireLoginStartedFrom(t *testing.T, s *Server, req login.StartRequest, change func(*http.Request)) login.StartResponse {
	t.Helper()
	reply := postLogin(s, "/login", req, change)
	var response login.StartResponse
	if reply.status != http.StatusOK || json.Unmarshal(reply.body, &response) != nil {
		t.Fatalf("start: HTTP %d: %s", reply.status, reply.body)
	}
	requireEnrolHeaders(t, reply)
	if !slices.Equal(response.Harnesses, invite.Harnesses) || response.NameRule != invite.NameRule || !login.ValidRequestID(response.RequestID) {
		t.Fatalf("missing login rules or request ID: %+v", response)
	}
	return response
}

func loginPeer(address string) func(*http.Request) {
	return func(r *http.Request) { r.RemoteAddr = address }
}

func TestLoginRequestGuards(t *testing.T) {
	s := loginGatewayFixture(t)
	valid := loginRequest(t, "codex")
	for _, path := range []string{"/login", "/login/collect"} {
		t.Run(path, func(t *testing.T) {
			requireEnrolError(t, postLogin(s, path, valid, func(r *http.Request) { r.Host = "other.test" }), 403, "forbidden")
			requireEnrolError(t, postLogin(s, path, valid, func(r *http.Request) { r.Header.Set("Origin", "") }), 403, "forbidden")
			reply := postLogin(s, path, valid, func(r *http.Request) { r.Method = http.MethodGet })
			requireEnrolError(t, reply, 405, "method_not_allowed")
			if reply.header.Get("Allow") != http.MethodPost {
				t.Fatal("method refusal missed Allow header")
			}
			requireEnrolError(t, postLogin(s, path, valid, func(r *http.Request) { r.Header.Set("Content-Type", "text/plain") }), 400, "invalid_request")
			requireEnrolError(t, postLogin(s, path, strings.Repeat("x", 4097), nil), 400, "invalid_request")
		})
	}
	for _, value := range []string{"bad", valid.PublicKey + "=", strings.Repeat("A", 43), strings.Repeat("A", 42) + "B"} {
		requireEnrolError(t, postLogin(s, "/login", login.StartRequest{Protocol: login.Protocol, PublicKey: value, Harness: "codex"}, nil), 400, "invalid_request")
	}
	for _, body := range []string{
		`{"Public_key":"` + valid.PublicKey + `","harness":"codex"}`,
		`{"public_key":"` + valid.PublicKey + `","harness":"codex","harness":"cli"}`,
		`{"public_key":"` + valid.PublicKey + `","harness":"codex","name":"alice"}`,
	} {
		requireEnrolError(t, postLogin(s, "/login", body, nil), 400, "invalid_request")
	}
	reply := postLogin(s, "/login", login.StartRequest{Protocol: login.Protocol, PublicKey: valid.PublicKey, Harness: "unknown"}, nil)
	var rules login.StartResponse
	if reply.status != 400 || json.Unmarshal(reply.body, &rules) != nil || !slices.Equal(rules.Harnesses, invite.Harnesses) || rules.NameRule != invite.NameRule {
		t.Fatalf("unsupported harness: HTTP %d %s", reply.status, reply.body)
	}
	requireEnrolError(t, postLogin(s, "/login/collect", login.CollectRequest{RequestID: "../../file"}, nil), 400, "invalid_request")
	// The server has no Cairn client, stream or database. A request that touched any of them
	// would fail here. An unauthenticated POST can still deposit a pending request.
	requireLoginStarted(t, s, valid)
}

func TestLoginRefusesOtherProtocolsBeforeStoringARequest(t *testing.T) {
	s := loginGatewayFixture(t)
	key := loginRequest(t, "codex").PublicKey
	for _, body := range []string{
		`{"public_key":"` + key + `","harness":"codex"}`,
		`{"public_key":"` + key + `","harness":"unknown"}`,
		`{"protocol":1,"public_key":"` + key + `","harness":"codex"}`,
		`{"protocol":3,"public_key":"` + key + `","harness":"codex"}`,
	} {
		requireEnrolError(t, postLogin(s, "/login", body, nil), http.StatusUpgradeRequired, "upgrade_required")
	}
	if entries, err := os.ReadDir(s.cfg.LoginsDir); err != nil || len(entries) != 0 {
		t.Fatalf("a refused protocol left %d requests: %v", len(entries), err)
	}
}

func TestLoginRoutesDisabledWithoutDirectory(t *testing.T) {
	s := loginGatewayFixture(t)
	for _, path := range []string{"/login?x=1", "/login/collect?x=1", "/login/", "/login/collect/"} {
		if reply := postLogin(s, path, "{}", nil); reply.status != http.StatusNotFound {
			t.Fatalf("%s: HTTP %d", path, reply.status)
		}
	}
	s.cfg.LoginsDir = ""
	for _, path := range []string{"/login", "/login/collect"} {
		if reply := postLogin(s, path, "{}", nil); reply.status != http.StatusNotFound {
			t.Fatalf("%s: HTTP %d", path, reply.status)
		}
	}
}

func TestLoginSeparateRateBucketsAndPrivateDirectory(t *testing.T) {
	s := loginGatewayFixture(t)
	now := time.Now()
	s.now = func() time.Time { return now }
	req := loginRequest(t, "codex")
	started := requireLoginStarted(t, s, req)
	for range loginStartBurst - 1 {
		requireLoginStarted(t, s, req)
	}
	requireEnrolError(t, postLogin(s, "/login", req, nil), 429, "rate_limited")
	for range loginCollectBurst {
		reply := postLogin(s, "/login/collect", login.CollectRequest{RequestID: started.RequestID}, nil)
		if reply.status != 200 || strings.TrimSpace(string(reply.body)) != `{"status":"pending"}` {
			t.Fatalf("pending: HTTP %d %s", reply.status, reply.body)
		}
	}
	requireEnrolError(t, postLogin(s, "/login/collect", login.CollectRequest{RequestID: started.RequestID}, nil), 429, "rate_limited")
	if reply := postLogin(s, "/enrol", "{}", nil); reply.status != http.StatusNotFound {
		t.Fatalf("login enabled enrol: HTTP %d", reply.status)
	}
	now = now.Add(time.Minute)
	if err := os.Chmod(s.cfg.LoginsDir, 0755); err != nil {
		t.Fatal(err)
	}
	requireEnrolError(t, postLogin(s, "/login", req, nil), 503, "unavailable")
	requireEnrolError(t, postLogin(s, "/login/collect", login.CollectRequest{RequestID: started.RequestID}, nil), 503, "unavailable")
}

func TestLoginQueueBoundAndExpiry(t *testing.T) {
	s := loginGatewayFixture(t)
	now := time.Now().UTC().Truncate(time.Second)
	s.now = func() time.Time { return now }
	req := loginRequest(t, "codex")
	first := requireLoginStarted(t, s, req)
	if !first.ExpiresAt.Equal(now.Add(login.Lifetime)) {
		t.Fatalf("expiry %s, want %s", first.ExpiresAt, now.Add(login.Lifetime))
	}
	now = now.Add(6 * time.Second)
	if again := requireLoginStarted(t, s, req); again.RequestID != first.RequestID || !again.ExpiresAt.Equal(first.ExpiresAt) {
		t.Fatal("a retry changed the request ID or extended the expiry")
	}
	for i := 1; i < login.MaxPending; i++ {
		now = now.Add(6 * time.Second)
		peer := loginPeer(fmt.Sprintf("198.51.100.%d:1000", i))
		requireLoginStartedFrom(t, s, loginRequest(t, "codex"), peer)
	}
	newReq := loginRequest(t, "codex")
	requireEnrolError(t, postLogin(s, "/login", newReq, nil), 409, "queue_full")
	requireLoginStarted(t, s, req)
	now = first.ExpiresAt
	requireEnrolError(t, postLogin(s, "/login/collect", login.CollectRequest{RequestID: first.RequestID}, nil), 410, "denied_or_expired")
	requireLoginStarted(t, s, newReq)
	entries, err := os.ReadDir(s.cfg.LoginsDir)
	if err != nil || len(entries) != login.MaxPending {
		t.Fatalf("pruned directory has %d entries: %v", len(entries), err)
	}
}

func TestLoginOneSourceCannotStarveAnother(t *testing.T) {
	for _, tc := range []struct {
		name  string
		peers [3]string
	}{
		{"IPv4-mapped", [3]string{"192.0.2.1:1000", "[::ffff:192.0.2.1]:2000", "192.0.2.1:3000"}},
		{"IPv6 /64", [3]string{"[2001:db8::1]:1000", "[2001:db8::2]:2000", "[2001:db8::3]:3000"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := loginGatewayFixture(t)
			now := time.Now()
			s.now = func() time.Time { return now }
			firstPeer, secondPeer, thirdPeer := loginPeer(tc.peers[0]), loginPeer(tc.peers[1]), loginPeer(tc.peers[2])
			otherPeer := loginPeer("192.0.2.2:1000")
			first := requireLoginStartedFrom(t, s, loginRequest(t, "codex"), firstPeer)
			requireLoginStartedFrom(t, s, loginRequest(t, "codex"), secondPeer)
			for range loginStartBurst - login.MaxPendingPerSource {
				requireEnrolError(t, postLogin(s, "/login", loginRequest(t, "codex"), thirdPeer), 409, "source_full")
			}
			requireEnrolError(t, postLogin(s, "/login", loginRequest(t, "codex"), secondPeer), 429, "rate_limited")
			firstPoll := login.CollectRequest{RequestID: first.RequestID}
			for range loginCollectBurst {
				if reply := postLogin(s, "/login/collect", firstPoll, firstPeer); reply.status != 200 {
					t.Fatalf("first source poll: HTTP %d %s", reply.status, reply.body)
				}
			}
			requireEnrolError(t, postLogin(s, "/login/collect", firstPoll, secondPeer), 429, "rate_limited")
			second := requireLoginStartedFrom(t, s, loginRequest(t, "codex"), otherPeer)
			reply := postLogin(s, "/login/collect", login.CollectRequest{RequestID: second.RequestID}, otherPeer)
			if reply.status != 200 || strings.TrimSpace(string(reply.body)) != `{"status":"pending"}` {
				t.Fatalf("second source poll: HTTP %d %s", reply.status, reply.body)
			}
		})
	}
}

func TestLoginRateSourcesStayBoundedAndRecoverAfterIdle(t *testing.T) {
	var limits loginSourceLimits
	now := time.Now()
	for i := range maxLoginRateSources {
		addr := netip.AddrFrom4([4]byte{192, 0, byte(i >> 8), byte(i)})
		if !limits.allow(addr, now, loginStartBurst, loginStartsPerMinute) {
			t.Fatalf("source %s rejected before the table filled", addr)
		}
	}
	newSource := netip.MustParseAddr("198.51.100.1")
	if limits.allow(newSource, now, loginStartBurst, loginStartsPerMinute) || len(limits.buckets) != maxLoginRateSources {
		t.Fatal("a new source exceeded the table capacity")
	}
	if !limits.allow(newSource, now.Add(time.Minute), loginStartBurst, loginStartsPerMinute) || len(limits.buckets) != 1 {
		t.Fatal("an idle table did not make space for a new source")
	}
}

func TestConcurrentLoginRequestsStayIdempotent(t *testing.T) {
	s := loginGatewayFixture(t)
	const clients = 5
	req := loginRequest(t, "codex")
	var wg sync.WaitGroup
	replies := make(chan enrolReply, clients)
	for range clients {
		wg.Go(func() { replies <- postLogin(s, "/login", req, nil) })
	}
	wg.Wait()
	close(replies)
	var first string
	for reply := range replies {
		if reply.status != http.StatusOK {
			t.Fatalf("start: HTTP %d %s", reply.status, reply.body)
		}
		if first == "" {
			first = string(reply.body)
		}
		if string(reply.body) != first {
			t.Fatal("concurrent retries returned different receipts")
		}
	}
	entries, err := os.ReadDir(s.cfg.LoginsDir)
	if err != nil || len(entries) != 1 {
		t.Fatalf("concurrent requests left %d files: %v", len(entries), err)
	}
}

func TestLoginApprovalWaitsForMappingAndIsPrunedAtExpiry(t *testing.T) {
	s := loginGatewayFixture(t)
	now := time.Now().UTC().Truncate(time.Second)
	s.now = func() time.Time { return now }
	started := requireLoginStarted(t, s, loginRequest(t, "codex"))
	request, err := login.Find(s.cfg.LoginsDir, started.RequestID, s.loginCADigest, now)
	if err != nil {
		t.Fatal(err)
	}
	key, err := ecdh.X25519().GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	secret, err := invite.NewSecret()
	if err != nil {
		t.Fatal(err)
	}
	record, err := invite.Seal(secret, "cairn1.test-approved", "alice", "codex", principalA, request.ExpiresAt)
	if err != nil {
		t.Fatal(err)
	}
	if err := login.Publish(s.cfg.LoginsDir, request, login.Approval{PublicKey: login.EncodeKey(key.PublicKey()), Record: record}, s.now, func(*os.File) error { return nil }); err != nil {
		t.Fatal(err)
	}
	collect := login.CollectRequest{RequestID: started.RequestID}
	reply := postLogin(s, "/login/collect", collect, nil)
	if reply.status != 200 || !strings.Contains(string(reply.body), `"status":"pending"`) {
		t.Fatalf("served an approval before its principal loaded: %s", reply.body)
	}
	s.principals = map[string]string{principalA: "alice"}
	reply = postLogin(s, "/login/collect", collect, nil)
	if reply.status != 200 || !strings.Contains(string(reply.body), `"status":"approved"`) {
		t.Fatalf("did not serve the loaded approval: %s", reply.body)
	}
	now = started.ExpiresAt
	requireEnrolError(t, postLogin(s, "/login/collect", collect, nil), 410, "denied_or_expired")
	if entries, err := os.ReadDir(s.cfg.LoginsDir); err != nil || len(entries) != 0 {
		t.Fatalf("expired approval left %d records: %v", len(entries), err)
	}
}
