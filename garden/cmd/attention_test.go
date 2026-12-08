package cmd

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/spf13/cobra"
)

func TestRemoteCommandsDoNotAcquireLocalGardenRuntime(t *testing.T) {
	for _, command := range []*cobra.Command{newConnectCommand(), newAttendCommand(), newDoctorCommand()} {
		called := false
		root := &cobra.Command{Use: "garden", PersistentPreRunE: func(*cobra.Command, []string) error { called = true; return nil }}
		root.SetOut(io.Discard)
		root.SetErr(io.Discard)
		root.AddCommand(command)
		root.SetArgs([]string{command.Name(), "--profile", "/definitely-missing-garden-profile"})
		if err := root.Execute(); err == nil {
			t.Fatal("missing profile accepted")
		}
		if called {
			t.Fatal("remote command touched the local daemon bootstrap")
		}
	}
}

func TestDoctorReadinessCannotCheckOrResumeHost(t *testing.T) {
	command := newDoctorCommand()
	command.SetOut(io.Discard)
	command.SetErr(io.Discard)
	command.SetArgs([]string{"--readiness", "--host", "--profile", "/missing-profile"})
	if err := command.Execute(); err == nil || !strings.Contains(err.Error(), "group") {
		t.Fatalf("readiness did not reject mutually exclusive host flag: %v", err)
	}
}

func TestDoctorReadinessEmitsObservationRatherThanTreatingExitZeroAsReady(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusServiceUnavailable) }))
	defer server.Close()
	directory := t.TempDir()
	token := filepath.Join(directory, "token")
	if err := os.WriteFile(token, []byte("synthetic-readiness-token"), 0600); err != nil {
		t.Fatal(err)
	}
	profile := map[string]any{"garden_endpoint": server.URL + "/mcp", "credential_file": token, "instance_id": "11111111-1111-4111-8111-111111111111", "scope": map[string]any{"realm": "example", "segments": []map[string]string{{"kind": "project", "identifier": "garden"}}}, "classification": "internal", "participant": "worker", "adapter": "stdio"}
	data, err := json.Marshal(profile)
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(directory, "profile.json")
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	command := newDoctorCommand()
	var output bytes.Buffer
	command.SetOut(&output)
	command.SetErr(io.Discard)
	command.SetArgs([]string{"--profile", path, "--readiness"})
	if err := command.Execute(); err != nil {
		t.Fatal(err)
	}
	var observation struct {
		Schema    string `json:"schema_version"`
		Ready     bool   `json:"ready"`
		Reason    string `json:"reason"`
		Retryable bool   `json:"retryable"`
	}
	if err := json.Unmarshal(output.Bytes(), &observation); err != nil {
		t.Fatal(err)
	}
	if observation.Schema != "garden.readiness/v1" || observation.Ready || observation.Reason != "unavailable" || !observation.Retryable {
		t.Fatalf("wrong observation: %+v", observation)
	}
	if strings.Contains(output.String(), "synthetic-readiness-token") {
		t.Fatal("readiness leaked a credential")
	}
}

func TestConnectProfileAndHarnessAreExclusiveAndOneIsRequired(t *testing.T) {
	for _, args := range [][]string{{}, {"--profile", "/missing", "--harness", "claude"}} {
		command := newConnectCommand()
		command.SetOut(io.Discard)
		command.SetErr(io.Discard)
		command.SetArgs(args)
		if err := command.Execute(); err == nil {
			t.Fatalf("connect %v accepted", args)
		}
	}
}

func TestConnectHarnessRejectsUnsupportedHarnessBeforeTouchingHome(t *testing.T) {
	t.Setenv("GARDEN_HOME", "")
	command := newConnectCommand()
	command.SetOut(io.Discard)
	command.SetErr(io.Discard)
	command.SetArgs([]string{"--harness", "gemini"})
	err := command.Execute()
	if err == nil || err.Error() != "harness gemini is not supported yet" {
		t.Fatalf("unsupported harness not reported: %v", err)
	}
}

func TestConnectHarnessWithoutHomeServesStatusOnly(t *testing.T) {
	t.Setenv("GARDEN_HOME", t.TempDir())
	t.Setenv("GARDEN_IDENTITY", "")
	input := strings.Join([]string{
		`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}`,
		`{"jsonrpc":"2.0","method":"notifications/initialized"}`,
		`{"jsonrpc":"2.0","id":2,"method":"tools/list"}`,
		`{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"status","arguments":{}}}`,
	}, "\n") + "\n"
	command := newConnectCommand()
	var output bytes.Buffer
	command.SetOut(&output)
	command.SetErr(io.Discard)
	command.SetIn(strings.NewReader(input))
	command.SetArgs([]string{"--harness", "claude"})
	if err := command.Execute(); err != nil {
		t.Fatal(err)
	}
	text := output.String()
	for _, want := range []string{`"name":"status"`, `\"connected\":false`, "Garden is not connected in this session"} {
		if !strings.Contains(text, want) {
			t.Fatalf("disconnected output lacks %s: %s", want, text)
		}
	}
	if strings.Contains(text, "notifications/claude/channel") || strings.Contains(text, `"claude/channel"`) {
		t.Fatalf("disconnected session advertised a channel: %s", text)
	}
}

// The generic mcp harness is accepted and reads its own default from the Garden home.
func TestConnectGenericMCPHarnessIsAcceptedWithoutChannel(t *testing.T) {
	home := t.TempDir()
	body := `{"garden_endpoint":"https://garden.example/mcp","instance_id":"33333333-3333-4333-8333-333333333333","scope":{"realm":"example","segments":[]},"classification":"internal","defaults":{"claude":"spike"}}`
	if err := os.WriteFile(filepath.Join(home, "garden.json"), []byte(body), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("GARDEN_HOME", home)
	t.Setenv("GARDEN_IDENTITY", "")
	input := strings.Join([]string{
		`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}`,
		`{"jsonrpc":"2.0","method":"notifications/initialized"}`,
		`{"jsonrpc":"2.0","id":2,"method":"tools/list"}`,
	}, "\n") + "\n"
	command := newConnectCommand()
	var output bytes.Buffer
	command.SetOut(&output)
	command.SetErr(io.Discard)
	command.SetIn(strings.NewReader(input))
	command.SetArgs([]string{"--harness", "mcp"})
	if err := command.Execute(); err != nil {
		t.Fatal(err)
	}
	text := output.String()
	if !strings.Contains(text, "no default identity for mcp") {
		t.Fatalf("mcp default not looked up: %s", text)
	}
	if strings.Contains(text, "claude/channel") || strings.Contains(text, "acknowledge_delivery") {
		t.Fatalf("mcp session advertised a channel: %s", text)
	}
}
