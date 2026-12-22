package cmd

import (
	"bufio"
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/veridian69/cairn/garden/internal/garden"
	"github.com/veridian69/cairn/garden/internal/gardenauth"
	"github.com/veridian69/cairn/garden/internal/transport"
)

const (
	connectAlicePrincipal = "11111111-1111-4111-8111-111111111111"
	connectBobPrincipal   = "22222222-2222-4222-8222-222222222222"
	connectInstance       = "33333333-3333-4333-8333-333333333333"
)

// toolCounter counts the gateway tool calls each bearer token makes. It also counts, as
// "poll_inbox after acknowledge", the polls that start after an acknowledgement has completed,
// which is when a runner is idle again and may be stopped without an uncertain delivery.
type toolCounter struct {
	mu    sync.Mutex
	calls map[string]int
	// dataDir is the gateway's store, for tests that let a lease run out.
	dataDir string
}

func (c *toolCounter) wrap(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		tool, token := "", strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
		if r.Body != nil {
			body, _ := io.ReadAll(r.Body)
			r.Body = io.NopCloser(bytes.NewReader(body))
			var req struct {
				Method string `json:"method"`
				Params struct {
					Name string `json:"name"`
				} `json:"params"`
			}
			if json.Unmarshal(body, &req) == nil && req.Method == "tools/call" {
				tool = req.Params.Name
				c.mu.Lock()
				c.calls[token+" "+tool]++
				if tool == "poll_inbox" && c.calls[token+" acknowledge done"] > 0 {
					c.calls[token+" poll_inbox after acknowledge"]++
				}
				c.mu.Unlock()
			}
		}
		next.ServeHTTP(w, r)
		if tool == "acknowledge" || tool == "heartbeat" {
			c.mu.Lock()
			c.calls[token+" "+tool+" done"]++
			c.mu.Unlock()
		}
	})
}

func (c *toolCounter) count(token, tool string) int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.calls[token+" "+tool]
}

// connectGateway starts a real gateway over a fresh stream for alice and bob, behind a tool counter.
func connectGateway(t *testing.T) (endpoint string, scope gardenauth.Scope, counter *toolCounter) {
	t.Helper()
	scope = gardenauth.Scope{Realm: "test", Segments: []gardenauth.Segment{}}
	auth := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		principal := map[string]string{"alice-token": connectAlicePrincipal, "bob-token": connectBobPrincipal}[strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")]
		if principal == "" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"instance_id": connectInstance, "product_version": "0.1.0",
			"contract_identity": "cairn.memory/v2", "contract_digest": strings.Repeat("a", 64),
			"mcp_contract_digest": strings.Repeat("b", 64), "principal_id": principal,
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
	central, err := garden.New(context.Background(), garden.Config{
		Listen: "127.0.0.1:0", DataDir: dir, DaemonURLFile: daemonURL,
		Auth:       gardenauth.Config{Endpoint: auth.URL + "/memory/v2/diagnose", InstanceID: connectInstance, Scope: scope, Classification: "internal"},
		Principals: map[string]string{connectAlicePrincipal: "alice", connectBobPrincipal: "bob"},
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = central.Close() })
	counter = &toolCounter{calls: map[string]int{}, dataDir: dir}
	server := httptest.NewServer(counter.wrap(central.Handler()))
	t.Cleanup(server.Close)
	return server.URL + "/mcp", scope, counter
}

// connectSession runs `garden connect --harness HARNESS` over pipes until stop is called. A
// background reader drains every frame the server writes, so the server never blocks on an
// unread frame, and next waits for one for a bounded time.
type connectSession struct {
	t       *testing.T
	in      *io.PipeWriter
	frames  chan json.RawMessage
	encoder *json.Encoder
	done    chan error
}

func startConnect(t *testing.T, harness string) *connectSession {
	t.Helper()
	inReader, inWriter := io.Pipe()
	outReader, outWriter := io.Pipe()
	command := newConnectCommand()
	command.SetIn(inReader)
	command.SetOut(outWriter)
	command.SetErr(io.Discard)
	command.SetArgs([]string{"--harness", harness})
	command.SilenceUsage, command.SilenceErrors = true, true
	s := &connectSession{t: t, in: inWriter, frames: make(chan json.RawMessage, 256), encoder: json.NewEncoder(inWriter), done: make(chan error, 1)}
	go func() {
		decoder := json.NewDecoder(bufio.NewReader(outReader))
		for {
			var raw json.RawMessage
			if decoder.Decode(&raw) != nil {
				close(s.frames)
				return
			}
			s.frames <- raw
		}
	}()
	go func() {
		err := command.Execute()
		_ = outWriter.Close()
		s.done <- err
	}()
	t.Cleanup(func() { _ = inWriter.Close(); _ = outReader.Close() })
	return s
}

func (s *connectSession) send(frame map[string]any) {
	s.t.Helper()
	frame["jsonrpc"] = "2.0"
	if err := s.encoder.Encode(frame); err != nil {
		s.t.Fatal(err)
	}
}

// next returns the next frame the server writes, as raw text and decoded, waiting at most 10 seconds.
func (s *connectSession) next() (string, map[string]any) {
	s.t.Helper()
	var raw json.RawMessage
	select {
	case got, ok := <-s.frames:
		if !ok {
			s.t.Fatal("connect closed its output")
		}
		raw = got
	case <-time.After(10 * time.Second):
		s.t.Fatal("no frame from connect within 10 seconds")
	}
	var frame map[string]any
	if err := json.Unmarshal(raw, &frame); err != nil {
		s.t.Fatal(err)
	}
	return string(raw), frame
}

// acknowledged reports whether frame is the successful acknowledge_delivery reply to request id.
func acknowledged(frame map[string]any, id float64) bool {
	result, _ := frame["result"].(map[string]any)
	content, _ := result["structuredContent"].(map[string]any)
	return frame["id"] == id && content["acknowledged"] == true
}

func (s *connectSession) stop() {
	s.t.Helper()
	_ = s.in.Close()
	select {
	case err := <-s.done:
		if err != nil {
			s.t.Fatalf("connect ended with %v", err)
		}
	case <-time.After(10 * time.Second):
		buf := make([]byte, 1<<20)
		s.t.Fatalf("connect did not stop\n%s", buf[:runtime.Stack(buf, true)])
	}
}

func waitCount(t *testing.T, cond func() bool, message string) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			t.Fatal(message)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// bobHome writes a Garden home whose every harness default is bob and selects it.
func bobHome(t *testing.T, endpoint string) {
	t.Helper()
	home := t.TempDir()
	config := `{"garden_endpoint":"` + endpoint + `","instance_id":"` + connectInstance + `","scope":{"realm":"test","segments":[]},"classification":"internal","defaults":{"mcp":"bob","claude":"bob","opencode":"bob"}}`
	if err := os.WriteFile(filepath.Join(home, "garden.json"), []byte(config), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(home, "identities"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(home, "identities", "bob.token"), []byte("bob-token\n"), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("GARDEN_HOME", home)
	t.Setenv("GARDEN_IDENTITY", "")
}

// A connected `garden connect --harness mcp` session offers no channel, holds and renews the
// lease, and leaves an addressed message pending: it reads it with read_messages without polling
// or acknowledging, and a later Claude session on the same identity still receives it.
func TestConnectMCPHarnessLeavesAddressedMessagesForAPushSession(t *testing.T) {
	endpoint, _, counter := connectGateway(t)
	bobHome(t, endpoint)

	generic := startConnect(t, "mcp")
	generic.send(map[string]any{"id": 1, "method": "initialize", "params": map[string]string{"protocolVersion": "2025-11-25"}})
	initText, _ := generic.next()
	if strings.Contains(initText, "claude/channel") || !strings.Contains(initText, "read_messages") {
		t.Fatalf("mcp initialise offers a channel or lacks the read_messages instructions: %s", initText)
	}
	generic.send(map[string]any{"method": "notifications/initialized"})
	generic.send(map[string]any{"id": 2, "method": "tools/list"})
	listText, list := generic.next()
	if list["id"] != float64(2) {
		t.Fatalf("first frame after initialisation is not the tools/list reply: %s", listText)
	}
	if strings.Contains(listText, "acknowledge_delivery") || !strings.Contains(listText, `"read_messages"`) {
		t.Fatalf("mcp tool surface is wrong: %s", listText)
	}
	// One heartbeat takes the lease at connect; the heartbeat loop renews it at once.
	waitCount(t, func() bool { return counter.count("bob-token", "heartbeat") >= 2 }, "mcp session did not renew its lease")

	alice, err := garden.Dial(context.Background(), garden.ClientConfig{Endpoint: endpoint, Token: "alice-token"})
	if err != nil {
		t.Fatal(err)
	}
	defer alice.Close()
	sent, err := alice.Send(context.Background(), garden.SendArgs{Content: "addressed to bob", Recipients: []string{"bob"}})
	if err != nil {
		t.Fatal(err)
	}
	messageID := sent.Message.ID

	generic.send(map[string]any{"id": 3, "method": "tools/call", "params": map[string]any{"name": "read_messages", "arguments": map[string]any{}}})
	readText, _ := generic.next()
	if !strings.Contains(readText, messageID) || !strings.Contains(readText, "addressed to bob") {
		t.Fatalf("read_messages does not return the addressed message: %s", readText)
	}
	generic.send(map[string]any{"id": 4, "method": "tools/call", "params": map[string]any{"name": "status", "arguments": map[string]any{}}})
	if statusText, _ := generic.next(); !strings.Contains(statusText, "tools_only") {
		t.Fatalf("mcp status does not report tools_only: %s", statusText)
	}
	if polls, acks := counter.count("bob-token", "poll_inbox"), counter.count("bob-token", "acknowledge"); polls != 0 || acks != 0 {
		t.Fatalf("mcp session polled %d and acknowledged %d times", polls, acks)
	}
	generic.stop()

	push := startConnect(t, "claude")
	channelID := func(frame map[string]any) any {
		if frame["method"] != "notifications/claude/channel" {
			return nil
		}
		return frame["params"].(map[string]any)["meta"].(map[string]any)["message_id"]
	}
	push.send(map[string]any{"id": 1, "method": "initialize", "params": map[string]string{"protocolVersion": "2025-11-25"}})
	if text, frame := push.next(); frame["id"] != float64(1) {
		t.Fatalf("claude initialise reply missing: %s", text)
	}
	push.send(map[string]any{"method": "notifications/initialized"})
	probeText, probe := push.next()
	probeID := channelID(probe)
	if probeID == nil {
		t.Fatalf("claude session did not send its probe: %s", probeText)
	}
	push.send(map[string]any{"id": 2, "method": "tools/call", "params": map[string]any{"name": "acknowledge_delivery", "arguments": map[string]any{"message_id": probeID}}})
	// Confirming the probe wakes the runner before stdio replies, so the reply to request 2 and the
	// delivery may arrive in either order, with repeated probes among them. Both are required.
	deadline := time.Now().Add(15 * time.Second)
	replied, delivered := false, false
	for !replied || !delivered {
		if time.Now().After(deadline) {
			t.Fatalf("within 15 seconds: probe reply %v, delivery of %s %v", replied, messageID, delivered)
		}
		text, frame := push.next()
		switch got := channelID(frame); {
		case frame["id"] == float64(2):
			if !acknowledged(frame, 2) {
				t.Fatalf("probe acknowledgement refused: %s", text)
			}
			replied = true
		case got == probeID:
		case got == messageID:
			delivered = true
		default:
			t.Fatalf("unexpected frame while waiting for the message the mcp session left pending (%s): %s", messageID, text)
		}
	}
	push.send(map[string]any{"id": 3, "method": "tools/call", "params": map[string]any{"name": "acknowledge_delivery", "arguments": map[string]any{"message_id": messageID}}})
	for {
		text, frame := push.next()
		if channelID(frame) == probeID {
			continue
		}
		if !acknowledged(frame, 3) {
			t.Fatalf("message acknowledgement refused or out of order: %s", text)
		}
		break
	}
	waitCount(t, func() bool { return counter.count("bob-token", "acknowledge") == 1 }, "claude session did not acknowledge the message at the gateway")
	waitCount(t, func() bool { return counter.count("bob-token", "poll_inbox after acknowledge") > 0 }, "claude session did not return to polling")
	push.stop()
}

// expireLeases lets every session lease at the gateway run out, as 120 seconds without a renewal do.
func (c *toolCounter) expireLeases(t *testing.T) {
	t.Helper()
	db, err := sql.Open("sqlite", filepath.Join(c.dataDir, "state.db")+"?_pragma=busy_timeout(5000)")
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	if _, err := db.Exec("UPDATE garden_inbox SET lease_until=0"); err != nil {
		t.Fatal(err)
	}
}

// call makes one tool call and returns its reply, passing over notifications such as the probe.
func (s *connectSession) call(id int, tool string, args map[string]any) (text string, isError bool) {
	s.t.Helper()
	s.send(map[string]any{"id": id, "method": "tools/call", "params": map[string]any{"name": tool, "arguments": args}})
	for {
		raw, frame := s.next()
		if frame["id"] != float64(id) {
			continue
		}
		result, _ := frame["result"].(map[string]any)
		return raw, result["isError"] == true
	}
}

// A session whose lease ran out keeps working while nobody else holds the identity. Once another
// consumer has taken the identity over, its very next read or send is refused by the gateway,
// before any heartbeat could tell the session, and it stays refused when the other one is gone.
func TestConnectHarnessIsStatusOnlyAfterTakeover(t *testing.T) {
	for _, harness := range []string{"mcp", "claude", "opencode"} {
		t.Run(harness, func(t *testing.T) {
			endpoint, _, counter := connectGateway(t)
			bobHome(t, endpoint)
			ctx := context.Background()
			session := startConnect(t, harness)
			session.send(map[string]any{"id": 1, "method": "initialize", "params": map[string]string{"protocolVersion": "2025-11-25"}})
			session.next()
			session.send(map[string]any{"method": "notifications/initialized"})
			waitCount(t, func() bool { return counter.count("bob-token", "heartbeat done") >= 2 }, "session did not renew its lease")

			counter.expireLeases(t)
			if text, refused := session.call(2, "send_message", map[string]any{"content": "after an outage"}); refused {
				t.Fatalf("send refused although nobody took the identity over: %s", text)
			}

			other, err := garden.Dial(ctx, garden.ClientConfig{Endpoint: endpoint, Token: "bob-token"})
			if err != nil {
				t.Fatal(err)
			}
			defer other.Close()
			if _, err := other.Heartbeat(ctx, garden.HeartbeatArgs{ConsumerID: uuid.NewString()}); err != nil {
				t.Fatal(err)
			}
			text, refused := session.call(3, "send_message", map[string]any{"content": "after the takeover"})
			if !refused || !strings.Contains(text, "taken over") || !strings.Contains(text, "To reconnect") {
				t.Fatalf("send after the takeover = %s, want a refusal that says how to reconnect", text)
			}
			counter.expireLeases(t)
			if text, refused := session.call(4, "read_messages", map[string]any{}); !refused || !strings.Contains(text, "taken over") {
				t.Fatalf("read after the takeover = %s, want a refusal", text)
			}
			if text, refused := session.call(5, "status", map[string]any{}); refused || !strings.Contains(text, "lease_lost") {
				t.Fatalf("status after the takeover = %s, want lease_lost", text)
			}
			history, err := other.Read(ctx, garden.ReadArgs{})
			if err != nil || len(history.Messages) != 1 || history.Messages[0].Content != "after an outage" {
				t.Fatalf("history = %+v, %v; want only the message sent before the takeover", history.Messages, err)
			}
			session.stop()

			// Reconnecting is a new connection: it takes the free lease and works again.
			again := startConnect(t, harness)
			again.send(map[string]any{"id": 1, "method": "initialize", "params": map[string]string{"protocolVersion": "2025-11-25"}})
			again.next()
			again.send(map[string]any{"method": "notifications/initialized"})
			if text, refused := again.call(2, "send_message", map[string]any{"content": "reconnected"}); refused {
				t.Fatalf("send after reconnecting refused: %s", text)
			}
			again.stop()
		})
	}
}
