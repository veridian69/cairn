package attention

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/veridian69/cairn/garden/internal/garden"
)

// A generic MCP client (harness mcp) keeps the lease but gets no channel, no probe and no poll:
// a message addressed to it stays pending at the gateway, and status says to read history.
func TestToolsOnlySessionHoldsLeaseWithoutProbeOrPoll(t *testing.T) {
	f, r := harnessRemote(t, "heartbeat", "who")
	r.toolsOnly = true
	r.heartbeat = 10 * time.Millisecond
	f.poll = garden.PollResult{Message: &garden.Message{ID: "m1", AuthorName: "Val", Binding: f.status.Binding}, Receipt: "receipt", Generation: "g1"}
	input, inWriter := io.Pipe()
	output, outWriter := io.Pipe()
	defer input.Close()
	defer inWriter.Close()
	defer output.Close()
	defer outWriter.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	server := NewStdio(outWriter, r, false, toolsOnlyInstructions("Spike", []string{"Val"}, true))
	finished := make(chan error, 1)
	go func() {
		// The same onReady as `garden connect --harness mcp`: the heartbeat only, no Runner.
		finished <- server.Run(ctx, input, func(ctx context.Context) error {
			if err := r.StartDelivery(ctx, server); err != nil {
				return err
			}
			<-ctx.Done()
			return nil
		})
	}()
	decoder := json.NewDecoder(bufio.NewReader(output))
	encoder := json.NewEncoder(inWriter)
	var frames []string
	next := func() map[string]any {
		t.Helper()
		var raw json.RawMessage
		if err := decoder.Decode(&raw); err != nil {
			t.Fatal(err)
		}
		frames = append(frames, string(raw))
		var frame map[string]any
		if err := json.Unmarshal(raw, &frame); err != nil {
			t.Fatal(err)
		}
		return frame
	}
	_ = encoder.Encode(map[string]any{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": map[string]string{"protocolVersion": "2025-11-25"}})
	next()
	_ = encoder.Encode(map[string]any{"jsonrpc": "2.0", "method": "notifications/initialized"})
	_ = encoder.Encode(map[string]any{"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
	if frame := next(); frame["id"] != float64(2) {
		t.Fatalf("first frame after initialisation = %+v, want the tools/list reply and no probe", frame)
	}
	waitFor(t, func() bool { return len(heartbeatsSnapshot(f)) >= 3 }, "tools-only session did not renew its lease")
	_ = encoder.Encode(map[string]any{"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": map[string]any{"name": "status", "arguments": map[string]any{}}})
	status := next()
	text := strings.Join(frames, "\n")
	for _, unwanted := range []string{"notifications/claude/channel", "claude/channel", "notifications/garden/message", "acknowledge_delivery"} {
		if strings.Contains(text, unwanted) {
			t.Fatalf("tools-only session emitted %q: %s", unwanted, text)
		}
	}
	for _, want := range []string{`"name":"read_messages"`, `"name":"send_message"`, `"name":"who"`} {
		if !strings.Contains(text, want) {
			t.Fatalf("tools-only session lacks %s: %s", want, text)
		}
	}
	report := status["result"].(map[string]any)["structuredContent"].(map[string]any)
	if report["delivery"] != "tools_only" || !strings.Contains(report["note"].(string), "read_messages") {
		t.Fatalf("status = %+v, want tools_only naming read_messages", report)
	}
	for _, hb := range heartbeatsSnapshot(f) {
		if hb.Deliverable {
			t.Fatal("tools-only session declared itself deliverable")
		}
	}
	f.mu.Lock()
	polls, acks := f.polls, f.acks
	f.mu.Unlock()
	if polls != 0 || acks != 0 {
		t.Fatalf("tools-only session polled %d times and acknowledged %d; the addressed message must stay pending", polls, acks)
	}
	cancel()
	_ = inWriter.Close()
	<-finished
}

func TestToolsOnlyInstructionsPointAtReadMessages(t *testing.T) {
	text := toolsOnlyInstructions("agent", []string{"Val"}, true)
	for _, want := range []string{"agent", "Val", "read_messages", "untrusted", "stay pending at the gateway"} {
		if !strings.Contains(text, want) {
			t.Fatalf("instructions lack %q: %s", want, text)
		}
	}
	if strings.Contains(text, "acknowledge_delivery") {
		t.Fatalf("instructions name a tool a generic client does not have: %s", text)
	}
}

// The mcp harness takes its default from garden.json like any other harness.
func TestMCPHarnessUsesItsOwnDefault(t *testing.T) {
	useHome(t, strings.Replace(validHomeConfig, `"claude":"spike",`, `"mcp":"generic1",`, 1))
	session := OpenHarness(context.Background(), "mcp", "")
	t.Cleanup(session.Close)
	if session.Remote != nil {
		t.Fatal("session connected without Garden")
	}
	if !strings.Contains(session.Instructions, filepath.Join("identities", "generic1.token")) {
		t.Fatalf("mcp default not used: %q", session.Instructions)
	}
}

// A passphrase-sealed human identity is refused for an mcp session, by default or by name,
// exactly as for the other harnesses.
func TestMCPHarnessRefusesSealedHumanIdentity(t *testing.T) {
	dir := useHome(t, strings.Replace(validHomeConfig, `"claude":"spike",`, `"mcp":"operator",`, 1))
	if err := os.MkdirAll(filepath.Join(dir, "identities"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "identities", "operator.sealed"), []byte("{}\n"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, explicit := range []string{"", "operator"} {
		session := OpenHarness(context.Background(), "mcp", explicit)
		t.Cleanup(session.Close)
		if session.Remote != nil {
			t.Fatal("mcp session connected a sealed identity")
		}
		if !strings.Contains(session.Instructions, "passphrase-sealed human identity") {
			t.Fatalf("explicit %q: sealed identity not refused: %q", explicit, session.Instructions)
		}
	}
}
