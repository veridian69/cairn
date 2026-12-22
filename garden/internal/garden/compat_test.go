package garden

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sort"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/google/uuid"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// The structs below are the response shapes clients built before delivery reporting.
// They are decoded with DisallowUnknownFields, as the pre-upgrade client does.
type legacyStatusResult struct {
	Binding      Binding  `json:"binding"`
	Participant  string   `json:"participant"`
	Generation   string   `json:"generation"`
	Participants []string `json:"participants"`
}

// callRaw calls a tool through the MCP session and decodes its structured content strictly
// into out, exactly as a client that predates this change would.
func callRaw(t *testing.T, c *Client, name string, args any, out any) {
	t.Helper()
	result, err := c.session.CallTool(context.Background(), &mcp.CallToolParams{Name: name, Arguments: args})
	if err != nil {
		t.Fatalf("%s: %v", name, err)
	}
	if result.IsError {
		t.Fatalf("%s returned an error result: %+v", name, result.Content)
	}
	raw, err := json.Marshal(result.StructuredContent)
	if err != nil {
		t.Fatal(err)
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(out); err != nil {
		t.Fatalf("%s response does not decode with the pre-upgrade shape: %v\n%s", name, err, raw)
	}
}

func jsonKeys(t *testing.T, v any) []string {
	t.Helper()
	raw, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil {
		t.Fatal(err)
	}
	keys := make([]string, 0, len(fields))
	for k := range fields {
		keys = append(keys, k)
	}
	return keys
}

func TestPreUpgradeClientsDecodeNewGatewayResponses(t *testing.T) {
	f := newFixture(t)
	ctx := context.Background()
	alice := f.client("alice")

	var status legacyStatusResult
	callRaw(t, alice, "status", struct{}{}, &status)
	if status.Participant != "alice" || len(status.Participants) != 2 {
		t.Fatalf("legacy status = %+v", status)
	}

	// A send without report_delivery returns exactly the plain message shape.
	var sent Message
	callRaw(t, alice, "send_message", SendArgs{Content: "legacy send", Recipients: []string{"bob"}}, &sent)
	if sent.Content != "legacy send" || sent.ID == "" {
		t.Fatalf("legacy send = %+v", sent)
	}
	raw, err := alice.session.CallTool(ctx, &mcp.CallToolParams{Name: "send_message", Arguments: SendArgs{Content: "shape", Recipients: []string{"bob"}}})
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(strings.Join(jsonKeys(t, raw.StructuredContent), ","), "deliveries") {
		t.Fatal("plain send leaked the per-recipient deliveries field")
	}
	if !reflect.DeepEqual(sorted(jsonKeys(t, raw.StructuredContent)), sorted(jsonKeys(t, Message{}))) {
		t.Fatalf("plain send keys = %v, want the Message keys", jsonKeys(t, raw.StructuredContent))
	}

	// The pre-upgrade poll path still decodes its response.
	bob := f.client("bob")
	var polled PollResult
	callRaw(t, bob, "poll_inbox", PollArgs{ConsumerID: uuid.NewString()}, &polled)
	if polled.Message == nil || polled.Message.Content != "legacy send" {
		t.Fatalf("legacy poll = %+v", polled)
	}
}

func TestNewClientOptsInToDeliveryReportingOnlyWhenAdvertised(t *testing.T) {
	f := newFixture(t)
	ctx := context.Background()
	alice := f.client("alice")
	if !alice.Supports("heartbeat") || !alice.Supports("who") {
		t.Fatal("new gateway tools not advertised")
	}
	sent, err := alice.Send(ctx, SendArgs{Content: "reported", Recipients: []string{"bob"}})
	if err != nil {
		t.Fatal(err)
	}
	if len(sent.Deliveries) != 1 || sent.Deliveries[0].Recipient != "bob" {
		t.Fatalf("new client send deliveries = %+v", sent.Deliveries)
	}

	// Against a gateway that does not advertise heartbeat, the client sends no report flag
	// and reads the plain message shape into SendResult.Message.
	legacy := f.client("alice")
	legacy.tools = map[string]bool{"send_message": true, "status": true}
	plain, err := legacy.Send(ctx, SendArgs{Content: "plain", Recipients: []string{"bob"}})
	if err != nil || plain.ID == "" || plain.Deliveries != nil {
		t.Fatalf("send with older tool list = %+v, %v", plain, err)
	}
	if _, err := legacy.Heartbeat(ctx, HeartbeatArgs{ConsumerID: uuid.NewString()}); err == nil {
		t.Fatal("heartbeat issued against a gateway without it")
	}
}

func sorted(keys []string) []string {
	out := append([]string(nil), keys...)
	sort.Strings(out)
	return out
}

// The arguments a gateway built before the lease fence accepts. Its schema refuses any other.
type unfencedSendArgs struct {
	Content        string   `json:"content"`
	Recipients     []string `json:"recipients,omitempty"`
	ReplyTo        string   `json:"reply_to,omitempty"`
	ReportDelivery bool     `json:"report_delivery,omitempty"`
}
type unfencedReadArgs struct {
	AfterSeq   uint64 `json:"after_seq,omitempty"`
	Generation string `json:"generation,omitempty"`
	Limit      int    `json:"limit,omitempty"`
	Tail       int    `json:"tail,omitempty"`
}
type unfencedPollArgs struct {
	ConsumerID  string `json:"consumer_id"`
	WaitSeconds int    `json:"wait_seconds,omitempty"`
}
type unfencedHeartbeatArgs struct {
	ConsumerID  string `json:"consumer_id"`
	Deliverable bool   `json:"deliverable"`
}

// unfencedGateway serves the tools of a gateway built before the lease fence and calls onSend
// for every message it posts.
func unfencedGateway(onSend func()) http.Handler {
	server := mcp.NewServer(&mcp.Implementation{Name: "garden", Version: "old"}, nil)
	register(server, "send_message", "", func(context.Context, unfencedSendArgs) (any, error) {
		onSend()
		return SendResult{Message: Message{ID: "m"}}, nil
	})
	register(server, "read_messages", "", func(context.Context, unfencedReadArgs) (any, error) { return ReadResult{Messages: []Message{}}, nil })
	register(server, "poll_inbox", "", func(context.Context, unfencedPollArgs) (any, error) { return PollResult{}, nil })
	register(server, "heartbeat", "", func(context.Context, unfencedHeartbeatArgs) (any, error) { return HeartbeatResult{}, nil })
	return mcp.NewStreamableHTTPHandler(func(*http.Request) *mcp.Server { return server }, &mcp.StreamableHTTPOptions{Stateless: true, JSONResponse: true})
}

func TestClientSendsNoLeaseFenceToAGatewayWithoutIt(t *testing.T) {
	old := httptest.NewServer(unfencedGateway(func() {}))
	defer old.Close()
	ctx, consumer := context.Background(), uuid.NewString()
	client, err := Dial(ctx, ClientConfig{Endpoint: old.URL + "/mcp", Token: "token"})
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	if sent, err := client.Send(ctx, SendArgs{Content: "hi", ConsumerID: consumer}); err != nil || sent.ID != "m" {
		t.Fatalf("send = %+v, %v", sent, err)
	}
	if _, err := client.Read(ctx, ReadArgs{ConsumerID: consumer}); err != nil {
		t.Fatalf("read = %v", err)
	}
	if _, err := client.Poll(ctx, PollArgs{ConsumerID: consumer, Renew: true}); err != nil {
		t.Fatalf("poll = %v", err)
	}
	if _, err := client.Heartbeat(ctx, HeartbeatArgs{ConsumerID: consumer, Renew: true}); err != nil {
		t.Fatalf("heartbeat = %v", err)
	}
	// Why the client must look first: the older gateway refuses the unknown argument.
	result, err := client.session.CallTool(ctx, &mcp.CallToolParams{Name: "send_message", Arguments: SendArgs{Content: "hi", ConsumerID: consumer}})
	if err != nil || !result.IsError {
		t.Fatalf("the older gateway accepted consumer_id, so this test proves nothing: %+v, %v", result, err)
	}
}

// A connected client keeps working when the gateway is replaced by one from before the lease
// fence, whichever call meets the older gateway first, and posts each message once.
func TestConnectedClientSurvivesAGatewayRollback(t *testing.T) {
	ctx, consumer := context.Background(), uuid.NewString()
	// The caller of a read or send checks its lease and repeats a call that did nothing.
	repeat := func(call func() error) error {
		err := call()
		if errors.Is(err, ErrArgumentsRefused) {
			err = call()
		}
		return err
	}
	calls := map[string]func(*Client) error{
		"send_message": func(c *Client) error {
			return repeat(func() error {
				_, err := c.Send(ctx, SendArgs{Content: "hi", ConsumerID: consumer})
				return err
			})
		},
		"read_messages": func(c *Client) error {
			return repeat(func() error {
				_, err := c.Read(ctx, ReadArgs{ConsumerID: consumer})
				return err
			})
		},
		"heartbeat": func(c *Client) error {
			_, err := c.Heartbeat(ctx, HeartbeatArgs{ConsumerID: consumer, Renew: true})
			return err
		},
		"poll_inbox": func(c *Client) error {
			_, err := c.Poll(ctx, PollArgs{ConsumerID: consumer, Renew: true})
			return err
		},
	}
	for first, call := range calls {
		t.Run(first, func(t *testing.T) {
			client, gateway := rollbackGateway(t)
			if err := call(client); err != nil {
				t.Fatalf("%s before the rollback = %v", first, err)
			}
			gateway.rolledBack.Store(true)
			if err := call(client); err != nil {
				t.Fatalf("%s after the rollback = %v", first, err)
			}
			if posted := gateway.posted.Load(); first == "send_message" && posted != 1 {
				t.Fatalf("message posted %d times, want once", posted)
			}
		})
	}
}

// rollback is a gateway that a test can replace with an older one under a connected client.
type rollback struct {
	rolledBack atomic.Bool
	// posted counts the messages the older gateway posted.
	posted atomic.Int32
	// intercept, when set, may answer a request to the older gateway itself, by returning true.
	intercept func(w http.ResponseWriter, body string, old http.Handler, r *http.Request) bool
}

func rollbackGateway(t *testing.T) (*Client, *rollback) {
	t.Helper()
	f, g := newFixture(t), &rollback{}
	old := unfencedGateway(func() { g.posted.Add(1) })
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !g.rolledBack.Load() {
			f.srv.Handler().ServeHTTP(w, r)
			return
		}
		body, _ := io.ReadAll(r.Body)
		r.Body = io.NopCloser(bytes.NewReader(body))
		if g.intercept == nil || !g.intercept(w, string(body), old, r) {
			old.ServeHTTP(w, r)
		}
	}))
	t.Cleanup(server.Close)
	client, err := Dial(context.Background(), ClientConfig{Endpoint: server.URL + "/mcp", Token: "bob"})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = client.Close() })
	return client, g
}

// A message is sent again only after a refusal that proves nothing was posted.
func TestSendIsNeverRepeatedAfterAnUncertainOutcome(t *testing.T) {
	ctx := context.Background()
	args := SendArgs{Content: "hi", ConsumerID: uuid.NewString()}

	client, gateway := rollbackGateway(t)
	client.fences.Store(false) // the older gateway runs the tool
	gateway.intercept = func(w http.ResponseWriter, body string, old http.Handler, r *http.Request) bool {
		if !strings.Contains(body, "tools/call") {
			return false
		}
		old.ServeHTTP(httptest.NewRecorder(), r) // posted, but the answer is lost
		w.WriteHeader(http.StatusBadGateway)
		return true
	}
	gateway.rolledBack.Store(true)
	if _, err := client.Send(ctx, args); err == nil || errors.Is(err, ErrArgumentsRefused) {
		t.Fatalf("send with a lost answer = %v, want an uncertain failure", err)
	}
	if posted := gateway.posted.Load(); posted != 1 {
		t.Fatalf("message posted %d times, want once", posted)
	}

	// Without the tool list the client cannot tell why the arguments were refused, so it stops at
	// the refusal; the next call looks again.
	client, gateway = rollbackGateway(t)
	gateway.intercept = func(w http.ResponseWriter, body string, _ http.Handler, _ *http.Request) bool {
		if strings.Contains(body, "tools/list") {
			w.WriteHeader(http.StatusBadGateway)
			return true
		}
		return false
	}
	gateway.rolledBack.Store(true)
	if _, err := client.Send(ctx, args); !errors.Is(err, ErrArgumentsRefused) || gateway.posted.Load() != 0 {
		t.Fatalf("send = %v with %d posted, want a certain refusal", err, gateway.posted.Load())
	}
	gateway.intercept = nil
	if _, err := client.Send(ctx, args); !errors.Is(err, ErrArgumentsRefused) || gateway.posted.Load() != 0 {
		t.Fatalf("send = %v with %d posted, want a refusal that finds the older gateway", err, gateway.posted.Load())
	}
	if _, err := client.Send(ctx, args); err != nil || gateway.posted.Load() != 1 {
		t.Fatalf("next send = %v with %d posted, want one", err, gateway.posted.Load())
	}
}
