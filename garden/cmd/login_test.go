package cmd

import (
	"bytes"
	"context"
	"crypto/ecdh"
	"crypto/rand"
	"crypto/tls"
	"encoding/json"
	"errors"
	"io"
	"io/fs"
	"log"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/veridian69/cairn/garden/internal/attention"
	"github.com/veridian69/cairn/garden/internal/garden"
	"github.com/veridian69/cairn/garden/internal/identityseal"
	"github.com/veridian69/cairn/garden/internal/invite"
	"github.com/veridian69/cairn/garden/internal/login"
	"github.com/veridian69/cairn/garden/internal/transport"
)

type loginFixture struct {
	*invFixture
	loginsDir string
	unit      string
}

// loginTerminal stands in for the requester's controlling terminal.
type loginTerminal struct{ typed, shown bytes.Buffer }

func (l *loginTerminal) Read(p []byte) (int, error)  { return l.typed.Read(p) }
func (l *loginTerminal) Write(p []byte) (int, error) { return l.shown.Write(p) }
func (l *loginTerminal) Close() error                { return nil }

func newLoginTerminal(t *testing.T) *loginTerminal {
	t.Helper()
	terminal := &loginTerminal{}
	setOpenTerminal(t, func() (io.ReadWriteCloser, error) { return terminal, nil })
	return terminal
}

func setOpenTerminal(t *testing.T, open func() (io.ReadWriteCloser, error)) {
	t.Helper()
	previous := openTerminal
	openTerminal = open
	t.Cleanup(func() { openTerminal = previous })
}

// answerFrom reads the answer code from the output of garden approve.
func answerFrom(t *testing.T, out string) string {
	t.Helper()
	_, rest, ok := strings.Cut(out, "\nAnswer code: ")
	answer, last, _ := strings.Cut(rest, "\n")
	code, err := login.ParseCode(answer)
	if !ok || err != nil || code != answer || last != "Read the answer code to the person who gave you the login code.\n" {
		t.Fatalf("no answer code in the approval output: %q", out)
	}
	return answer
}

func newLoginFixture(t *testing.T, overrides func(*garden.Config)) *loginFixture {
	t.Helper()
	fx := &loginFixture{invFixture: newInvFixture(t), unit: "garden-mcp.service"}
	fx.loginsDir = filepath.Join(fx.root, "logins")
	mustMkdir(t, fx.loginsDir, 0700)
	fx.writeConfig(func(c *garden.Config) {
		c.LoginsDir = fx.loginsDir
		c.InvitesDir = ""
		if overrides != nil {
			overrides(c)
		}
	})
	return fx
}

func (fx *loginFixture) approve(args ...string) (string, string, error) {
	command := newApproveCommand()
	var out, errOut bytes.Buffer
	command.SetOut(&out)
	command.SetErr(&errOut)
	command.SetArgs(append([]string{"--gateway-config", fx.configPath}, args...))
	command.SilenceUsage = true
	command.SilenceErrors = true
	err := command.Execute()
	return out.String(), errOut.String(), err
}

func (fx *loginFixture) pending(harness string, now time.Time) login.Request {
	fx.t.Helper()
	key, err := ecdh.X25519().GenerateKey(rand.Reader)
	if err != nil {
		fx.t.Fatal(err)
	}
	request, err := login.Start(fx.loginsDir, login.StartRequest{PublicKey: login.EncodeKey(key.PublicKey()), Harness: harness},
		fx.caDigest, netip.MustParseAddrPort("127.0.0.1:12345"), now)
	if err != nil {
		fx.t.Fatal(err)
	}
	return request
}

func (fx *loginFixture) noCairn() {
	fx.t.Helper()
	if calls, diagnoses := fx.fake.snapshot(); len(calls) != 0 || diagnoses != 0 {
		fx.t.Fatalf("unauthorised Cairn calls: %d admin, %d diagnostic", len(calls), diagnoses)
	}
}

func TestApproveRefusesUnknownExpiredAndMappedNamesAndCanDeny(t *testing.T) {
	fx := newLoginFixture(t, nil)
	expired := fx.pending("cli", time.Now().Add(-login.Lifetime))
	_, _, err := fx.approve(expired.Code("zen"), "--name", "zen", "--admin-token-file", fx.tokenPath)
	if err == nil || !strings.Contains(err.Error(), `no pending login matches this code for the name "zen"`) {
		t.Fatalf("expired request: %v", err)
	}
	if _, _, err := fx.approve("0000-0000-0000", "--deny", expired.ID); err == nil {
		t.Fatal("deny accepted a positional code as well")
	}
	_, _, err = fx.approve("0000-0000-0000", "--name", "zen", "--admin-token-file", fx.tokenPath)
	if err == nil || !strings.Contains(err.Error(), `no pending login matches this code for the name "zen"`) {
		t.Fatalf("unknown request: %v", err)
	}
	request := fx.pending("opencode", time.Now())
	list, _, err := fx.approve()
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(list, request.Code("zen")) || strings.Contains(list, request.Code("")) {
		t.Fatalf("pending list shows a confirmation code: %q", list)
	}
	for _, term := range []string{request.ID, "harness opencode", "age ", request.ExpiresAt.Format(time.RFC3339), "source 127.0.0.1:12345"} {
		if !strings.Contains(list, term) {
			t.Fatalf("pending list lacks %q: %q", term, list)
		}
	}
	_, _, err = fx.approve(request.Code("kay"), "--name", "kay", "--admin-token-file", fx.tokenPath)
	if err == nil || !strings.Contains(err.Error(), "--reissue") {
		t.Fatalf("mapped name: %v", err)
	}
	if _, _, err := fx.approve("--deny", request.Code("zen")); err == nil || !strings.Contains(err.Error(), "full request ID") {
		t.Fatalf("deny by code: %v", err)
	}
	if _, _, err := fx.approve("--deny", expired.ID); err == nil || !strings.Contains(err.Error(), "no pending Garden login has this request ID") {
		t.Fatalf("deny an unknown request ID: %v", err)
	}
	if out, _, err := fx.approve("--deny", request.ID); err != nil || out != "denied Garden login "+request.ID+"\n" {
		t.Fatalf("deny by request ID: %q, %v", out, err)
	}
	if _, err := login.Find(fx.loginsDir, request.ID, fx.caDigest, time.Now()); err != login.ErrMissing {
		t.Fatalf("denied request still available: %v", err)
	}
	if list, _, err := fx.approve(); err != nil || !strings.Contains(list, "no pending") {
		t.Fatalf("list after denial: %q, %v", list, err)
	}
	fx.noCairn()
}

func TestApproveRefusesAmbiguousCode(t *testing.T) {
	fx := newLoginFixture(t, nil)
	request := fx.pending("opencode", time.Now())
	// Supply two entries for the same confirmation to exercise collision handling without a
	// search for a 60-bit collision.
	other := request
	other.ID = "other"
	if _, err := matchLogin([]login.Request{request, other}, request.Code("zen"), "zen"); err == nil || !strings.Contains(err.Error(), "ambiguous") {
		t.Fatalf("ambiguous code: %v", err)
	}
}

func TestApproveRevokesAfterIssuanceFailureAndLeavesRequestPending(t *testing.T) {
	fx := newLoginFixture(t, nil)
	request := fx.pending("cli", time.Now())
	fx.fake.ingestOff = true
	before := fx.configBytes()
	out, errOut, err := fx.approve(request.Code("zen"), "--name", "zen", "--admin-token-file", fx.tokenPath)
	if err == nil || !strings.Contains(err.Error(), "check credential") {
		t.Fatalf("approval with invalid credential: %v", err)
	}
	current, findErr := login.Find(fx.loginsDir, request.ID, fx.caDigest, time.Now())
	if findErr != nil || current.Approval != nil || !bytes.Equal(before, fx.configBytes()) || out != "" {
		t.Fatalf("failed issuance published a result, changed the config or removed the request: %v", findErr)
	}
	requireLoginLedger(t, fx, 0)
	calls, _ := fx.fake.snapshot()
	if len(calls) != 5 || calls[3].route != "/v1/revoke-credential" || calls[4].route != "/v1/revoke-grant" ||
		calls[3].body["reason_code"] != inviteRevokeReason || calls[4].body["reason_code"] != inviteRevokeReason {
		t.Fatal("approval did not use invite's revocation path")
	}
	requireLoginNoCleartext(t, fx, out+errOut+err.Error())
}

func TestApproveRefusesShortWindowBeforeIssuance(t *testing.T) {
	fx := newLoginFixture(t, nil)
	now := time.Now().UTC().Truncate(time.Second)
	request := fx.pending("opencode", now.Add(login.ApprovalWindow-login.Lifetime-time.Second))
	before := fx.configBytes()
	out, err := fx.approveAt(request, func() time.Time { return now }, false)
	if !errors.Is(err, login.ErrTooLate) || out != "" {
		t.Fatalf("approval with less than two minutes to go: %q, %v", out, err)
	}
	fx.noCairn()
	requireFailedLoginState(t, fx, request, now, before, 0)
}

func TestApproveRevokesIfRequestAgesOutDuringIssuance(t *testing.T) {
	for _, tc := range []struct {
		name    string
		elapsed time.Duration
		want    error
	}{
		{"window closed", login.Lifetime - login.ApprovalWindow + time.Second, login.ErrTooLate},
		{"expired", login.Lifetime, login.ErrMissing},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fx := newLoginFixture(t, nil)
			start := time.Now().UTC().Truncate(time.Second)
			request := fx.pending("opencode", start)
			before := fx.configBytes()
			calls := 0
			out, err := fx.approveAt(request, func() time.Time {
				calls++
				if calls > 2 {
					return start.Add(tc.elapsed)
				}
				return start
			}, false)
			if !errors.Is(err, tc.want) || out != "" {
				t.Fatalf("late approval: %q, %v, want %v", out, err, tc.want)
			}
			requireFailedLoginState(t, fx, request, start.Add(tc.elapsed), before, 0)
			requireApprovalRevocations(t, fx, 5)
		})
	}
}

func TestApproveWithdrawsAfterMappingWriteFails(t *testing.T) {
	fx := newLoginFixture(t, nil)
	now := time.Now().UTC().Truncate(time.Second)
	request := fx.pending("opencode", now)
	calls := 0
	var competingConfig []byte
	out, err := fx.approveAt(request, func() time.Time {
		calls++
		if calls == 3 {
			// An independent config change between initial validation and the staged write.
			fx.writeConfig(func(cfg *garden.Config) {
				cfg.LoginsDir = fx.loginsDir
				cfg.InvitesDir = ""
				cfg.Principals[fx.principalID()] = "zen"
			})
			competingConfig = fx.configBytes()
		}
		return now
	}, false)
	if err == nil || !strings.Contains(err.Error(), "zen is already mapped") || out != "" {
		t.Fatalf("approval with competing mapping: %q, %v", out, err)
	}
	requireFailedLoginState(t, fx, request, now, competingConfig, 0)
	requireApprovalRevocations(t, fx, 5)
}

func TestApproveRevokesIfStoreBecomesUnavailable(t *testing.T) {
	fx := newLoginFixture(t, nil)
	now := time.Now().UTC().Truncate(time.Second)
	request := fx.pending("opencode", now)
	before := fx.configBytes()
	calls := 0
	out, err := fx.approveAt(request, func() time.Time {
		calls++
		if calls == 3 {
			if err := os.Chmod(fx.loginsDir, 0750); err != nil {
				t.Fatal(err)
			}
		}
		return now
	}, false)
	if err == nil || !strings.Contains(err.Error(), "publish login approval") || out != "" {
		t.Fatalf("approval when the store becomes unavailable: %q, %v", out, err)
	}
	if err := os.Chmod(fx.loginsDir, 0700); err != nil {
		t.Fatal(err)
	}
	requireFailedLoginState(t, fx, request, now, before, 0)
	requireApprovalRevocations(t, fx, 5)
}

func TestApproveWithdrawsAfterLedgerWriteFails(t *testing.T) {
	for _, reissue := range []bool{false, true} {
		name := "new name"
		if reissue {
			name = "reissue"
		}
		t.Run(name, func(t *testing.T) {
			fx := newLoginFixture(t, nil)
			ledgerPath := invite.LedgerPath(fx.configPath)
			wantEntries, wantCalls := 0, 5
			if reissue {
				first := fx.pending("opencode", time.Now())
				if _, _, err := fx.approve(first.Code("zen"), "--name", "zen", "--admin-token-file", fx.tokenPath, "--reload-unit", ""); err != nil {
					t.Fatal(err)
				}
				wantEntries, wantCalls = 1, 7
			} else {
				writeInvFile(t, ledgerPath, nil, 0600)
			}
			beforeLedger, err := os.ReadFile(ledgerPath)
			if err != nil {
				t.Fatal(err)
			}
			beforeConfig := fx.configBytes()
			now := time.Now().UTC().Truncate(time.Second)
			request := fx.pending("opencode", now)
			calls := 0
			out, err := fx.approveAt(request, func() time.Time {
				calls++
				if calls == 3 {
					// Initial ledger validation already passed. AppendLedger must now fail.
					if err := os.Chmod(ledgerPath, 0640); err != nil {
						t.Fatal(err)
					}
				}
				return now
			}, reissue)
			if err == nil || !strings.Contains(err.Error(), "record the issuance in the ledger") || out != "" {
				t.Fatalf("approval with a failed ledger write: %q, %v", out, err)
			}
			if err := os.Chmod(ledgerPath, 0600); err != nil {
				t.Fatal(err)
			}
			afterLedger, err := os.ReadFile(ledgerPath)
			if err != nil || !bytes.Equal(afterLedger, beforeLedger) {
				t.Fatalf("the failed approval changed the ledger: %v", err)
			}
			requireFailedLoginState(t, fx, request, now, beforeConfig, wantEntries)
			requireApprovalRevocations(t, fx, wantCalls)
		})
	}
}

func TestApproveReloadFailureKeepsCommittedApproval(t *testing.T) {
	fx := newLoginFixture(t, nil)
	fx.reloadErr = errors.New("fixture reload failure")
	now := time.Now().UTC().Truncate(time.Second)
	request := fx.pending("opencode", now)
	out, errOut, err := fx.approve(request.Code("zen"), "--name", "zen", "--admin-token-file", fx.tokenPath)
	if err != nil || !strings.Contains(out, "approved Garden login") || answerFrom(t, out) == "" || !strings.Contains(errOut, "login remains pending on the client until the gateway is reloaded") {
		t.Fatalf("approval with reload failure: %q, %q, %v", out, errOut, err)
	}
	current, err := login.Find(fx.loginsDir, request.ID, fx.caDigest, now)
	if err != nil || current.Approval == nil {
		t.Fatalf("reload failure lost the committed approval: %v", err)
	}
	cfg, err := garden.LoadConfig(fx.configPath)
	if err != nil || cfg.Principals[fx.fake.principal] != "zen" {
		t.Fatalf("reload failure lost the committed mapping: %v", err)
	}
	entry := requireLoginLedger(t, fx, 1)[0]
	if !entry.GrantPending() || !entry.CredentialPending() || entry.PrincipalID != fx.fake.principal {
		t.Fatal("reload failure changed the committed ledger entry")
	}
}

func (fx *loginFixture) approveAt(request login.Request, clock func() time.Time, reissue bool) (string, error) {
	cmd := newApproveCommand()
	var out bytes.Buffer
	cmd.SetContext(fx.t.Context())
	cmd.SetOut(&out)
	cmd.SetErr(io.Discard)
	err := runApprove(cmd, inviteOptions{name: "zen", gatewayConfig: fx.configPath, adminTokenFile: fx.tokenPath, reissue: reissue}, request.Code("zen"), false, clock)
	return out.String(), err
}

func requireFailedLoginState(t *testing.T, fx *loginFixture, request login.Request, now time.Time, config []byte, ledgerEntries int) {
	t.Helper()
	current, err := login.Find(fx.loginsDir, request.ID, fx.caDigest, now)
	if now.Before(request.ExpiresAt) {
		if err != nil || current != request || current.Approval != nil {
			t.Fatalf("failed approval did not leave the live request pending: %v", err)
		}
	} else if !errors.Is(err, login.ErrMissing) {
		t.Fatalf("expired request was retained: %v", err)
	}
	if !bytes.Equal(fx.configBytes(), config) || len(*fx.reloads) != 0 {
		t.Fatal("failed approval changed the gateway mapping or triggered a reload")
	}
	requireLoginLedger(t, fx, ledgerEntries)
}

func requireLoginLedger(t *testing.T, fx *loginFixture, want int) []invite.LedgerEntry {
	t.Helper()
	entries, err := invite.ReadLedger(invite.LedgerPath(fx.configPath))
	if err != nil || len(entries) != want {
		t.Fatalf("ledger has %d entries, want %d: %v", len(entries), want, err)
	}
	return entries
}

func requireApprovalRevocations(t *testing.T, fx *loginFixture, want int) {
	t.Helper()
	calls, _ := fx.fake.snapshot()
	if len(calls) != want || calls[want-2].route != "/v1/revoke-credential" || calls[want-1].route != "/v1/revoke-grant" ||
		calls[want-2].body["reason_code"] != inviteRevokeReason || calls[want-1].body["reason_code"] != inviteRevokeReason {
		t.Fatal("failed approval did not revoke the newly issued credential and grant")
	}
}

func TestApproveReissueUsesExistingPrincipalAndLedger(t *testing.T) {
	fx := newLoginFixture(t, nil)
	first := fx.pending("opencode", time.Now())
	if _, _, err := fx.approve(first.Code("zen"), "--name", "zen", "--admin-token-file", fx.tokenPath); err != nil {
		t.Fatal(err)
	}
	initial, err := invite.ReadLedger(invite.LedgerPath(fx.configPath))
	if err != nil || len(initial) != 1 {
		t.Fatalf("first approval ledger: %d entries, %v", len(initial), err)
	}
	second := fx.pending("opencode", time.Now())
	if _, _, err := fx.approve(second.Code("zen"), "--name", "zen", "--admin-token-file", fx.tokenPath, "--reissue", "--expires", "24h"); err != nil {
		t.Fatal(err)
	}
	ledger, err := invite.ReadLedger(invite.LedgerPath(fx.configPath))
	calls, _ := fx.fake.snapshot()
	if err != nil || len(ledger) != 2 || ledger[0].CredentialPending() || ledger[0].GrantPending() ||
		ledger[1].PrincipalID != initial[0].PrincipalID || len(*fx.reloads) != 1 ||
		len(calls) != 7 || calls[3].route != "/v1/create-grant" || calls[5].route != "/v1/revoke-credential" || calls[6].route != "/v1/revoke-grant" {
		t.Fatalf("reissue did not keep the principal and revoke the earlier issuance: %v", err)
	}
}

func requireLoginNoCleartext(t *testing.T, fx *loginFixture, logs string) {
	t.Helper()
	token := fx.fake.plaintext
	if token == "" || strings.Contains(logs, token) || strings.Contains(logs, invTestAdminToken) {
		t.Fatal("issued credential missing from fixture or appeared in output")
	}
	err := filepath.WalkDir(fx.loginsDir, func(path string, entry fs.DirEntry, err error) error {
		if err != nil || entry.IsDir() {
			return err
		}
		data, err := os.ReadFile(path)
		if err == nil && (bytes.Contains(data, []byte(token)) || bytes.Contains(data, []byte("cairn1."))) {
			t.Error("cleartext credential found in logins_dir")
		}
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
}

func (fx *loginFixture) serveLogin() (*httptest.Server, *bytes.Buffer) {
	t := fx.t
	t.Helper()
	daemonDir := t.TempDir()
	daemon, err := transport.NewServer(daemonDir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(daemon.Stop)
	stream, err := transport.NewStream(daemon.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(stream.Close)
	urlFile := filepath.Join(daemonDir, "daemon.url")
	writeInvFile(t, urlFile, []byte(daemon.ClientURL()), 0600)

	var handler http.Handler
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		handler.ServeHTTP(w, r)
	}))
	t.Cleanup(server.Close)
	var serverLog bytes.Buffer
	server.Config.ErrorLog = log.New(&serverLog, "", 0)
	ca, caKey := invTestCA(t, "login test CA")
	leaf, leafKey := invTestLeafAndKey(t, ca, caKey, "127.0.0.1")
	fx.caDigest = invite.CADigest(ca)
	writeInvFile(t, fx.chainPath, append(invPEM(leaf), invPEM(ca)...), 0600)
	server.TLS = &tls.Config{Certificates: []tls.Certificate{{Certificate: [][]byte{leaf.Raw, ca.Raw}, PrivateKey: leafKey}}}
	fx.writeConfig(func(c *garden.Config) {
		c.PublicEndpoint = "https://" + server.Listener.Addr().String() + "/mcp"
		c.Listen = server.Listener.Addr().String()
		c.DataDir = daemonDir
		c.DaemonURLFile = urlFile
		c.LoginsDir = fx.loginsDir
	})
	cfg, err := garden.LoadConfig(fx.configPath)
	if err != nil {
		t.Fatal(err)
	}
	central, err := garden.New(context.Background(), cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = central.Close() })
	handler = central.Handler()
	server.StartTLS()
	// Two fixtures share this global, so each answers only for its own unit.
	next := runCommand
	runCommand = func(ctx context.Context, name string, args ...string) ([]byte, error) {
		if args[len(args)-1] != fx.unit {
			return next(ctx, name, args...)
		}
		*fx.reloads = append(*fx.reloads, append([]string{name}, args...))
		reloaded, err := garden.LoadConfig(fx.configPath)
		if err != nil {
			return nil, err
		}
		return nil, central.Reload(ctx, reloaded)
	}
	return server, &serverLog
}

type loginOutput struct {
	bytes.Buffer
	onWaiting func()
}

func (w *loginOutput) Write(p []byte) (int, error) {
	n, err := w.Buffer.Write(p)
	if strings.HasPrefix(string(p), "Waiting for approval") {
		w.onWaiting()
	}
	return n, err
}

func TestLoginAndApproveInstallTheSameHomeAsJoin(t *testing.T) {
	for _, harness := range []string{"opencode", "cli"} {
		t.Run(harness, func(t *testing.T) {
			fx := newLoginFixture(t, nil)
			server, serverLog := fx.serveLogin()
			home := filepath.Join(fx.root, "client")
			t.Setenv("HOME", fx.root)
			t.Setenv("GARDEN_HOME", home)
			fx.passphraseErr = nil

			terminal := newLoginTerminal(t)
			var output loginOutput
			var operatorLog, answer string
			output.onWaiting = func() {
				fx.noCairn()
				pending, err := login.List(fx.loginsDir, fx.caDigest, time.Now())
				if err != nil || len(pending) != 1 {
					t.Fatalf("pending logins: %d, %v", len(pending), err)
				}
				request := pending[0]
				if !strings.Contains(output.String(), request.Code("zen")) || !strings.Contains(output.String(), fx.caDigest) {
					t.Fatal("client did not show the gateway's confirmation code and CA digest")
				}
				out, errOut, err := fx.approve(request.Code("zen"), "--name", "zen", "--admin-token-file", fx.tokenPath)
				if err != nil {
					t.Fatal(err)
				}
				if len(fx.prompts) != 0 {
					t.Fatal("approval asked the operator for a passphrase")
				}
				operatorLog = out + errOut
				answer = answerFrom(t, out)
				terminal.typed.WriteString(answer + "\n")
				collectWithoutClientKey(t, fx, server, request.ID)
			}

			command := newLoginCommand()
			command.SetArgs([]string{server.URL + "/mcp", "--name", "zen", "--harness", harness})
			command.SetOut(&output)
			if err := command.Execute(); err != nil {
				t.Fatal(err)
			}
			if !strings.Contains(output.String(), "joined Garden as zen") {
				t.Fatalf("no installed identity reported: %s", output.String())
			}
			if !strings.Contains(terminal.shown.String(), "Type the answer code the operator reads to you.") || strings.Contains(terminal.shown.String()+output.String()+serverLog.String(), answer) {
				t.Fatal("login did not ask for the answer code, or showed it")
			}
			requireLoginNoCleartext(t, fx, output.String()+terminal.shown.String()+operatorLog+serverLog.String())
			if len(*fx.reloads) != 1 || !slices.Equal((*fx.reloads)[0], []string{"systemctl", "reload", "garden-mcp.service"}) {
				t.Fatalf("approval reloads: %v", *fx.reloads)
			}

			// Redeem an offline invite for the exact same test credential on a separate home.
			secret, err := invite.NewSecret()
			if err != nil {
				t.Fatal(err)
			}
			token, principal := fx.fake.plaintext, fx.fake.principal
			expires := time.Now().Add(time.Hour)
			var record invite.Record
			if harness == "cli" {
				record, err = sealCLIInvite(secret, token, "zen", principal, expires, fx.passphrase)
			} else {
				record, err = invite.Seal(secret, token, "zen", harness, principal, expires)
			}
			if err != nil {
				t.Fatal(err)
			}
			if err := invite.Write(fx.invitesDir, record); err != nil {
				t.Fatal(err)
			}
			joinHome := filepath.Join(fx.root, "offline")
			code := invite.Code{Endpoint: server.URL + "/mcp", CASHA256: fx.caDigest, Secret: secret, Name: "zen", Harness: harness}
			if _, err := attention.Join(context.Background(), joinHome, code); err != nil {
				t.Fatal(err)
			}
			for _, file := range []string{"tls/internal-ca.pem", "garden.json"} {
				requireSameLoginFile(t, home, joinHome, file)
			}
			if harness == "cli" {
				if len(fx.prompts) != 1 || !fx.confirms[0] {
					t.Fatal("only the client should ask for a confirmed passphrase")
				}
				for _, dir := range []string{home, joinHome} {
					path := filepath.Join(dir, "identities/zen.sealed")
					data, err := os.ReadFile(path)
					if err != nil {
						t.Fatal(err)
					}
					opened, err := identityseal.Open("zen", data, fx.passphrase)
					if err != nil || opened != token || bytes.Contains(data, []byte(token)) {
						t.Fatal("cli file did not hold the passphrase-sealed issued credential")
					}
					if _, err := os.Stat(filepath.Join(dir, "identities/zen.token")); !os.IsNotExist(err) {
						t.Fatal("cli installation wrote a plaintext token file")
					}
				}
			} else {
				requireSameLoginFile(t, home, joinHome, "identities/zen.token")
				if len(fx.prompts) != 0 {
					t.Fatal("a harness login asked for a passphrase")
				}
			}
		})
	}
}

func TestApproveRefusesAnotherNameBeforeAnyCairnCall(t *testing.T) {
	fx := newLoginFixture(t, nil)
	server, _ := fx.serveLogin()
	home := filepath.Join(fx.root, "client")
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	_, err := attention.Login(ctx, home, server.URL+"/mcp", "alice", "opencode", "", func(info attention.LoginConfirmation) {
		out, _, err := fx.approve(info.Code, "--name", "zen", "--admin-token-file", fx.tokenPath)
		if err == nil || !strings.Contains(err.Error(), `no pending login matches this code for the name "zen"`) || out != "" {
			t.Errorf("approval under another name: %q, %v", out, err)
		}
		fx.noCairn()
		if pending, err := login.List(fx.loginsDir, fx.caDigest, time.Now()); err != nil || len(pending) != 1 {
			t.Errorf("the refused approval left %d pending requests: %v", len(pending), err)
		}
		cancel()
	}, nil, nil)
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("login after a refused approval: %v", err)
	}
	if _, err := os.Lstat(home); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("login created a home: %v", err)
	}
}

// The requester reaches a complete impostor gateway whose own approval opens correctly under the
// right name. Only the answer code tells it from the real gateway: the control case, where the
// requester types the impostor's answer, installs the impostor's credential.
func TestLoginRefusesImpostorGateway(t *testing.T) {
	for _, tc := range []struct {
		name string
		// answers returns what the requester types, given the client's request at the impostor.
		answers func(t *testing.T, real *loginFixture, realURL string, client login.Request, impostorAnswer string) string
		wantErr string
	}{
		{"no answer", func(*testing.T, *loginFixture, string, login.Request, string) string {
			return ""
		}, "cannot read the answer code"},
		{"operator approved the impostor's own request", func(t *testing.T, real *loginFixture, realURL string, _ login.Request, _ string) string {
			key, err := ecdh.X25519().GenerateKey(rand.Reader)
			if err != nil {
				t.Fatal(err)
			}
			return strings.Repeat(real.approveKey(realURL, login.EncodeKey(key.PublicKey()))+"\n", 3)
		}, "the answer code does not match"},
		{"client key relayed to the real gateway", func(t *testing.T, real *loginFixture, realURL string, client login.Request, _ string) string {
			return strings.Repeat(real.approveKey(realURL, client.PublicKey)+"\n", 3)
		}, "the answer code does not match"},
		{"control: the impostor's answer", func(_ *testing.T, _ *loginFixture, _ string, _ login.Request, impostorAnswer string) string {
			return impostorAnswer + "\n"
		}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			real, impostor := newLoginFixture(t, nil), newLoginFixture(t, nil)
			impostor.unit = "garden-impostor.service"
			realServer, _ := real.serveLogin()
			impostorServer, _ := impostor.serveLogin()
			home := filepath.Join(t.TempDir(), "client")
			t.Setenv("GARDEN_HOME", home)
			// The fixture created last supplies the passphrase prompt.
			impostor.passphraseErr = nil
			terminal := newLoginTerminal(t)
			var output loginOutput
			output.onWaiting = func() {
				pending, err := login.List(impostor.loginsDir, impostor.caDigest, time.Now())
				if err != nil || len(pending) != 1 {
					t.Fatalf("pending logins at the impostor: %d, %v", len(pending), err)
				}
				out, _, err := impostor.approve(pending[0].Code("zen"), "--name", "zen", "--admin-token-file", impostor.tokenPath, "--reload-unit", impostor.unit)
				if err != nil {
					t.Fatal(err)
				}
				terminal.typed.WriteString(tc.answers(t, real, realServer.URL, pending[0], answerFrom(t, out)))
			}
			command := newLoginCommand()
			command.SetArgs([]string{impostorServer.URL + "/mcp", "--name", "zen", "--harness", "cli"})
			command.SetOut(&output)
			command.SilenceUsage, command.SilenceErrors = true, true
			err := command.Execute()
			if !strings.Contains(terminal.shown.String(), "The gateway reports an approval.") {
				t.Fatalf("the impostor's approval did not reach the answer prompt: %v", err)
			}
			if tc.wantErr == "" {
				if err != nil || len(impostor.prompts) != 1 {
					t.Fatalf("control: %d passphrase prompts, %v", len(impostor.prompts), err)
				}
				data, err := os.ReadFile(filepath.Join(home, "identities", "zen.sealed"))
				if err != nil {
					t.Fatal(err)
				}
				if token, err := identityseal.Open("zen", data, impostor.passphrase); err != nil || token != impostor.fake.plaintext {
					t.Fatalf("control did not install the impostor's credential: %v", err)
				}
				return
			}
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) || len(real.prompts)+len(impostor.prompts) != 0 {
				t.Fatalf("impostor login: %d passphrase prompts, %v", len(real.prompts)+len(impostor.prompts), err)
			}
			if _, err := os.Lstat(home); !errors.Is(err, fs.ErrNotExist) {
				t.Fatalf("the impostor login created a home: %v", err)
			}
		})
	}
}

// approveKey requests a login for publicKey over HTTPS, approves it as zen and returns the answer.
func (fx *loginFixture) approveKey(origin, publicKey string) string {
	t := fx.t
	t.Helper()
	body, err := json.Marshal(login.StartRequest{Protocol: login.Protocol, PublicKey: publicKey, Harness: "cli"})
	if err != nil {
		t.Fatal(err)
	}
	client := &http.Client{Transport: &http.Transport{TLSClientConfig: &tls.Config{InsecureSkipVerify: true}, DisableKeepAlives: true}}
	reply, err := client.Post(origin+"/login", "application/json", bytes.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	defer reply.Body.Close()
	var started login.StartResponse
	if err := json.NewDecoder(reply.Body).Decode(&started); err != nil || reply.StatusCode != http.StatusOK {
		t.Fatalf("start at the real gateway: HTTP %d, %v", reply.StatusCode, err)
	}
	request, err := login.Find(fx.loginsDir, started.RequestID, fx.caDigest, time.Now())
	if err != nil {
		t.Fatal(err)
	}
	out, _, err := fx.approve(request.Code("zen"), "--name", "zen", "--admin-token-file", fx.tokenPath, "--reload-unit", fx.unit)
	if err != nil {
		t.Fatal(err)
	}
	return answerFrom(t, out)
}

func TestLoginWithoutATerminal(t *testing.T) {
	fx := newLoginFixture(t, nil)
	server, _ := fx.serveLogin()
	home := filepath.Join(fx.root, "client")
	t.Setenv("GARDEN_HOME", home)
	setOpenTerminal(t, func() (io.ReadWriteCloser, error) { return nil, errors.New("no tty") })
	run := func(out io.Writer, in io.Reader, args ...string) error {
		command := newLoginCommand()
		command.SetArgs(append([]string{server.URL + "/mcp", "--name", "zen"}, args...))
		command.SetOut(out)
		command.SetIn(in)
		ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
		defer cancel()
		command.SetContext(ctx)
		command.SilenceUsage, command.SilenceErrors = true, true
		return command.Execute()
	}
	for _, tc := range []struct {
		want string
		args []string
	}{
		{"use --answer-stdin, or ask for an invite", []string{"--harness", "opencode"}},
		{"a cli login needs a terminal", []string{"--harness", "cli"}},
		{"a cli login needs a terminal", []string{"--harness", "cli", "--answer-stdin"}},
		{"--ca-digest is empty", []string{"--harness", "opencode", "--answer-stdin", "--ca-digest", ""}},
	} {
		if err := run(io.Discard, strings.NewReader(""), tc.args...); err == nil || !strings.Contains(err.Error(), tc.want) {
			t.Fatalf("%v: %v", tc.args, err)
		}
	}
	if pending, err := login.List(fx.loginsDir, fx.caDigest, time.Now()); err != nil || len(pending) != 0 {
		t.Fatalf("a refused login reached the gateway: %d requests, %v", len(pending), err)
	}

	var output loginOutput
	var input bytes.Buffer
	output.onWaiting = func() {
		pending, err := login.List(fx.loginsDir, fx.caDigest, time.Now())
		if err != nil || len(pending) != 1 {
			t.Fatalf("pending logins: %d, %v", len(pending), err)
		}
		out, _, err := fx.approve(pending[0].Code("zen"), "--name", "zen", "--admin-token-file", fx.tokenPath)
		if err != nil {
			t.Fatal(err)
		}
		input.WriteString("\n0000-0000-0000\n" + answerFrom(t, out) + "\n")
	}
	if err := run(&output, &input, "--harness", "opencode", "--answer-stdin", "--ca-digest", fx.caDigest); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(output.String(), "Type the answer code") || !strings.Contains(output.String(), "joined Garden as zen") {
		t.Fatalf("login with --answer-stdin: %s", output.String())
	}
}

func collectWithoutClientKey(t *testing.T, fx *loginFixture, server *httptest.Server, id string) {
	t.Helper()
	// Collect with a separate HTTP client and a separate X25519 key. Possessing the RequestID
	// reveals the sealed approval and its metadata; it cannot open or consume the record.
	otherKey, err := ecdh.X25519().GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	var previous []byte
	for range 2 {
		body, _ := json.Marshal(login.CollectRequest{RequestID: id})
		reply, err := server.Client().Post(server.URL+"/login/collect", "application/json", bytes.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		raw, err := io.ReadAll(reply.Body)
		_ = reply.Body.Close()
		var response login.CollectResponse
		if err != nil || reply.StatusCode != http.StatusOK || json.Unmarshal(raw, &response) != nil ||
			response.Status != login.Approved || response.Record == nil {
			t.Fatalf("collect did not return a sealed approval: HTTP %d %v", reply.StatusCode, err)
		}
		if bytes.Contains(raw, []byte(fx.fake.plaintext)) || previous != nil && !bytes.Equal(previous, raw) {
			t.Fatal("collection exposed the token or spent the approval")
		}
		previous = raw
		gatewayKey, err := login.DecodeKey(response.PublicKey)
		if err != nil {
			t.Fatal(err)
		}
		secret, err := login.Secret(otherKey, gatewayKey, otherKey.PublicKey(), gatewayKey, fx.caDigest)
		if err != nil {
			t.Fatal(err)
		}
		if token, err := response.Record.Open(secret, time.Now()); err == nil || token != "" {
			t.Fatal("a second client opened the approval")
		}
	}
}

func requireSameLoginFile(t *testing.T, home, offline, file string) {
	t.Helper()
	path, baseline := filepath.Join(home, file), filepath.Join(offline, file)
	left, lerr := os.ReadFile(path)
	right, rerr := os.ReadFile(baseline)
	linfo, lstat := os.Stat(path)
	rinfo, rstat := os.Stat(baseline)
	if lerr != nil || rerr != nil || lstat != nil || rstat != nil || !bytes.Equal(left, right) || linfo.Mode() != rinfo.Mode() {
		t.Fatalf("login and offline join differ for %s", file)
	}
}
