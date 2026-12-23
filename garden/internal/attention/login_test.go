package attention

import (
	"context"
	"crypto/ecdh"
	"crypto/rand"
	"crypto/tls"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/veridian69/cairn/garden/internal/invite"
	"github.com/veridian69/cairn/garden/internal/login"
)

func respondLoginStart(t *testing.T, w http.ResponseWriter, r *http.Request) *ecdh.PublicKey {
	t.Helper()
	var req login.StartRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.Protocol != login.Protocol || !slices.Contains(invite.Harnesses, req.Harness) {
		t.Errorf("unexpected login request: %v", err)
		w.WriteHeader(http.StatusBadRequest)
		return nil
	}
	key, err := login.DecodeKey(req.PublicKey)
	if err != nil {
		t.Errorf("invalid client key: %v", err)
		w.WriteHeader(http.StatusBadRequest)
		return nil
	}
	_ = json.NewEncoder(w).Encode(login.StartResponse{
		RequestID: login.RequestID(key), Harnesses: invite.Harnesses, NameRule: invite.NameRule, ExpiresAt: time.Now().Add(login.Lifetime),
	})
	return key
}

func TestLoginWithDifferentCAShowsDifferentCodeAndCannotOpenRealApproval(t *testing.T) {
	realCA, _, _ := joinCA(t)
	interceptorCA, interceptorDER, interceptorKey := joinCA(t)
	clientPub := make(chan *ecdh.PublicKey, 1)
	joinGateway(t, joinServerCert(t, interceptorCA, interceptorKey, interceptorDER, joinTestHost), func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/login":
			if key := respondLoginStart(t, w, r); key != nil {
				clientPub <- key
			}
		case "/login/collect":
			clientKey := <-clientPub
			gateway, err := ecdh.X25519().GenerateKey(rand.Reader)
			if err != nil {
				t.Error(err)
				w.WriteHeader(http.StatusInternalServerError)
				return
			}
			secret, err := login.Secret(gateway, clientKey, clientKey, gateway.PublicKey(), invite.CADigest(realCA))
			if err != nil {
				t.Error(err)
				w.WriteHeader(http.StatusInternalServerError)
				return
			}
			record, err := invite.Seal(secret, joinTestToken, "alice", "opencode", "principal", time.Now().Add(login.Lifetime))
			if err != nil {
				t.Error(err)
				w.WriteHeader(http.StatusInternalServerError)
				return
			}
			_ = json.NewEncoder(w).Encode(login.CollectResponse{
				Status: login.Approved, PublicKey: login.EncodeKey(gateway.PublicKey()), Record: &record,
				Name: "alice", Harness: "opencode", Scope: &joinTestScope, Classification: "internal", InstanceID: joinTestInstance,
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	})
	home := filepath.Join(privateHome(t), "garden")
	var shown LoginConfirmation
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	_, err := Login(ctx, home, joinCode(interceptorDER).Endpoint, "alice", "opencode", "", func(info LoginConfirmation) {
		shown = info
		key := <-clientPub
		clientPub <- key
		realCode := login.ConfirmationCode(key, invite.CADigest(realCA), "alice")
		if info.Code == realCode || info.Code != login.ConfirmationCode(key, invite.CADigest(interceptorCA), "alice") {
			t.Error("the requester did not show a distinct code for the CA it saw")
		}
	}, unexpectedAnswer(t), unexpectedPassphrase(t))
	if shown.CADigest != invite.CADigest(interceptorCA) || err == nil || !strings.Contains(err.Error(), "cannot open the Garden login approval") {
		t.Fatalf("the different CA opened the real approval or was not captured: %v", err)
	}
	joinAbsent(t, home, "garden.json", "identities", "tls")
}

func TestLoginBindsCodeToTLSHandshakeBeforePosting(t *testing.T) {
	firstCA, firstDER, firstKey := joinCA(t)
	nextCA, nextDER, nextKey := joinCA(t)
	first := joinServerCert(t, firstCA, firstKey, firstDER, joinTestHost)
	next := joinServerCert(t, nextCA, nextKey, nextDER, joinTestHost)
	var rotated atomic.Bool
	var handshakes atomic.Int32
	var collects atomic.Int32
	firstKeySeen := make(chan *ecdh.PublicKey, 1)
	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/login" {
			if r.TLS == nil || !r.TLS.HandshakeComplete || handshakes.Load() != 1 || !r.Close {
				t.Error("the login POST must follow a completed handshake on a fresh, non-reusable connection")
			}
			firstKeySeen <- respondLoginStart(t, w, r)
		} else {
			collects.Add(1)
			w.WriteHeader(http.StatusGone)
		}
	}))
	srv.Config.ErrorLog = log.New(io.Discard, "", 0)
	srv.TLS = &tls.Config{GetCertificate: func(*tls.ClientHelloInfo) (*tls.Certificate, error) {
		handshakes.Add(1)
		if rotated.Load() {
			return &next, nil
		}
		return &first, nil
	}}
	srv.StartTLS()
	t.Cleanup(srv.Close)
	previous := joinDialContext
	joinDialContext = func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "tcp", srv.Listener.Addr().String())
	}
	t.Cleanup(func() { joinDialContext = previous })
	home := filepath.Join(privateHome(t), "garden")
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	_, err := Login(ctx, home, joinCode(firstDER).Endpoint, "alice", "opencode", "", func(info LoginConfirmation) {
		key := <-firstKeySeen
		digest := invite.CADigest(firstCA)
		if info.CADigest != digest || key == nil || info.Code != login.ConfirmationCode(key, digest, "alice") {
			t.Error("the confirmation did not bind the POST's public key to its connection's CA")
		}
		rotated.Store(true)
	}, unexpectedAnswer(t), unexpectedPassphrase(t))
	if !errors.Is(err, errLoginPin) || handshakes.Load() != 2 || collects.Load() != 0 {
		t.Fatalf("collection did not refuse the new CA before posting: %d handshakes, %d requests, %v", handshakes.Load(), collects.Load(), err)
	}
	joinAbsent(t, home, "garden.json", "identities", "tls")
}

func TestLoginPollsAfterPendingAndStopsAfterDenial(t *testing.T) {
	ca, der, key := joinCA(t)
	var polls atomic.Int32
	joinGateway(t, joinServerCert(t, ca, key, der, joinTestHost), func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/login" {
			respondLoginStart(t, w, r)
			return
		}
		if polls.Add(1) == 1 {
			_ = json.NewEncoder(w).Encode(login.CollectResponse{Status: login.Pending})
			return
		}
		w.WriteHeader(http.StatusGone)
	})
	home := filepath.Join(privateHome(t), "garden")
	ctx, cancel := context.WithTimeout(context.Background(), 12*time.Second)
	defer cancel()
	_, err := Login(ctx, home, joinCode(der).Endpoint, "alice", "opencode", "", func(LoginConfirmation) {}, unexpectedAnswer(t), unexpectedPassphrase(t))
	if !errors.Is(err, login.ErrMissing) || polls.Load() != 2 {
		t.Fatalf("denial result after %d polls: %v", polls.Load(), err)
	}
	joinAbsent(t, home, "garden.json", "identities", "tls")
}

func TestLoginRefusesUnsafeHomeBeforePosting(t *testing.T) {
	ca, der, key := joinCA(t)
	var posts atomic.Int32
	joinGateway(t, joinServerCert(t, ca, key, der, joinTestHost), func(w http.ResponseWriter, r *http.Request) {
		posts.Add(1)
		w.WriteHeader(http.StatusGone)
	})
	for _, tc := range []struct {
		name, want, extra, remove, identity string
	}{
		{name: "other endpoint", want: "differs from the requested endpoint"},
		{name: "missing pinned CA", want: "which is missing", remove: joinCAFile},
		{name: "token name clash", want: "identity alice is already in this home", identity: "alice.token"},
		{name: "sealed name clash", want: "identity alice is already in this home", identity: "alice.sealed"},
		{name: "default clash", want: "opencode already defaults to bob", extra: `,"defaults":{"opencode":"bob"}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			home := filepath.Join(privateHome(t), "garden")
			original := joinWriteHome(t, home, der, joinTestInstance, tc.extra)
			endpoint := joinCode(der).Endpoint
			if tc.name == "other endpoint" {
				endpoint = "https://other.test/mcp"
			}
			if tc.remove != "" {
				if err := os.Remove(filepath.Join(home, tc.remove)); err != nil {
					t.Fatal(err)
				}
			}
			if tc.identity != "" {
				if err := os.Mkdir(filepath.Join(home, "identities"), 0700); err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(filepath.Join(home, "identities", tc.identity), []byte("existing identity"), 0600); err != nil {
					t.Fatal(err)
				}
			}
			_, err := Login(t.Context(), home, endpoint, "alice", "opencode", "", unexpectedLoginConfirmation(t), unexpectedAnswer(t), unexpectedPassphrase(t))
			if err == nil || !strings.Contains(err.Error(), tc.want) || posts.Load() != 0 {
				t.Fatalf("preflight: %d POSTs, error %v, want %q", posts.Load(), err, tc.want)
			}
			joinFileEquals(t, filepath.Join(home, "garden.json"), original)
		})
	}
}

func TestLoginPinsFirstContactToTheHomesCA(t *testing.T) {
	pinnedCA, pinnedDER, pinnedKey := joinCA(t)
	otherCA, otherDER, otherKey := joinCA(t)
	for _, tc := range []struct {
		name      string
		cert      tls.Certificate
		wantPosts int32
		wantErr   string
	}{
		{"matching", joinServerCert(t, pinnedCA, pinnedKey, pinnedDER, joinTestHost), 1, "denied or has expired"},
		{"different", joinServerCert(t, otherCA, otherKey, otherDER, joinTestHost), 0, "a different certificate"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var posts atomic.Int32
			joinGateway(t, tc.cert, func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/login" {
					posts.Add(1)
					respondLoginStart(t, w, r)
					return
				}
				w.WriteHeader(http.StatusGone)
			})
			home := filepath.Join(privateHome(t), "garden")
			original := joinWriteHome(t, home, pinnedDER, joinTestInstance, "")
			_, err := Login(t.Context(), home, joinCode(pinnedDER).Endpoint, "alice", "opencode", "", func(info LoginConfirmation) {
				if info.CADigest != invite.CADigest(pinnedCA) {
					t.Error("the confirmation used a different CA")
				}
			}, unexpectedAnswer(t), unexpectedPassphrase(t))
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) || posts.Load() != tc.wantPosts {
				t.Fatalf("first contact: %d POSTs, error %v", posts.Load(), err)
			}
			joinFileEquals(t, filepath.Join(home, "garden.json"), original)
			joinAbsent(t, home, "identities")
		})
	}
}

func unexpectedLoginConfirmation(t *testing.T) func(LoginConfirmation) {
	t.Helper()
	return func(LoginConfirmation) { t.Error("login showed a confirmation before passing preflight") }
}

func unexpectedPassphrase(t *testing.T) func(string) ([]byte, error) {
	t.Helper()
	return func(string) ([]byte, error) {
		t.Error("login requested an unexpected passphrase")
		return nil, errors.New("unexpected passphrase")
	}
}

func unexpectedAnswer(t *testing.T) func(context.Context, string) (string, error) {
	t.Helper()
	return func(context.Context, string) (string, error) {
		t.Error("login asked for an answer code without a usable approval")
		return "", errors.New("unexpected answer prompt")
	}
}

// approvingGateway approves every login for name at once and sends the operator's answer code.
func approvingGateway(t *testing.T, name string) (string, <-chan string) {
	t.Helper()
	ca, der, caKey := joinCA(t)
	clientKeys, answers := make(chan *ecdh.PublicKey, 1), make(chan string, 1)
	joinGateway(t, joinServerCert(t, ca, caKey, der, joinTestHost), func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/login" {
			clientKeys <- respondLoginStart(t, w, r)
			return
		}
		clientKey := <-clientKeys
		gateway, err := ecdh.X25519().GenerateKey(rand.Reader)
		if err != nil {
			t.Error(err)
			return
		}
		secret, err := login.Secret(gateway, clientKey, clientKey, gateway.PublicKey(), invite.CADigest(ca))
		if err != nil {
			t.Error(err)
			return
		}
		answer, err := login.AnswerCode(secret)
		if err != nil {
			t.Error(err)
			return
		}
		record, err := invite.SealLogin(secret, joinTestToken, name, "cli", "principal", time.Now().Add(login.Lifetime))
		if err != nil {
			t.Error(err)
			return
		}
		answers <- answer
		_ = json.NewEncoder(w).Encode(login.CollectResponse{
			Status: login.Approved, PublicKey: login.EncodeKey(gateway.PublicKey()), Record: &record,
			Name: name, Harness: "cli", Scope: &joinTestScope, Classification: "internal", InstanceID: joinTestInstance,
		})
	})
	return joinCode(der).Endpoint, answers
}

func TestLoginInstallsOnlyAfterTheAnswerMatches(t *testing.T) {
	endpoint, answers := approvingGateway(t, "alice")
	home := filepath.Join(privateHome(t), "garden")
	typed := []string{"0000-0000-0000", "", "too short", "0000-0000-000U", "1111-1111-1111", "x"}
	asked, passphrases := 0, 0
	result, err := Login(t.Context(), home, endpoint, "alice", "cli", "", func(LoginConfirmation) {}, func(_ context.Context, prompt string) (string, error) {
		if _, err := os.Lstat(home); !errors.Is(err, os.ErrNotExist) || passphrases != 0 {
			t.Errorf("before the answer matched: home %v, %d passphrase prompts", err, passphrases)
		}
		if asked == 0 && prompt != loginAnswerPrompt {
			t.Errorf("first prompt %q", prompt)
		}
		if asked < len(typed) {
			asked++
			return typed[asked-1], nil
		}
		return strings.ToLower(strings.ReplaceAll(<-answers, "-", "")), nil
	}, func(string) ([]byte, error) {
		passphrases++
		return []byte(joinTestPass), nil
	})
	if err != nil || !result.Sealed || asked != len(typed) || passphrases != 1 {
		t.Fatalf("login after %d other answers and %d passphrase prompts: %v", asked, passphrases, err)
	}
	if _, err := os.Stat(filepath.Join(home, "identities", "alice.sealed")); err != nil {
		t.Fatal(err)
	}
}

func TestLoginWithoutAMatchingAnswerInstallsNothing(t *testing.T) {
	for _, tc := range []struct {
		name, want string
		input      string
		unread     int
		stop       bool
	}{
		{name: "three wrong answers", want: "the answer code does not match", input: "\n0000-0000-0000\nbad\n1111-1111-1111\n2222-2222-2222\nunread\n", unread: len("unread\n")},
		{name: "end of input", want: "cannot read the answer code: EOF", input: "0000-0000-0000\n"},
		{name: "stopped", want: "the login was stopped", stop: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			endpoint, _ := approvingGateway(t, "alice")
			home := filepath.Join(privateHome(t), "garden")
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			var in io.Reader = strings.NewReader(tc.input)
			if tc.stop {
				pipe, writer := io.Pipe()
				defer writer.Close()
				in = pipe
			}
			_, err := Login(ctx, home, endpoint, "alice", "cli", "", func(LoginConfirmation) {}, func(ctx context.Context, prompt string) (string, error) {
				if tc.stop {
					time.AfterFunc(20*time.Millisecond, cancel)
				}
				return ReadLoginAnswer(ctx, in, io.Discard, prompt)
			}, unexpectedPassphrase(t))
			if err == nil || !strings.Contains(err.Error(), tc.want) || !strings.Contains(err.Error(), "nothing was installed. Tell the operator: if they approved a login for alice, its credential must be replaced with --reissue") {
				t.Fatalf("login without a matching answer: %v", err)
			}
			if rest, _ := in.(*strings.Reader); rest != nil && rest.Len() != tc.unread {
				t.Fatalf("%d bytes of input left, want %d", rest.Len(), tc.unread)
			}
			if _, err := os.Lstat(home); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("login created a home: %v", err)
			}
		})
	}
}

// The client also refuses an approval under another name, which a genuine gateway cannot issue
// because its operator's name is part of the confirmation code.
func TestLoginRefusesApprovalForDifferentNameBeforeTheAnswer(t *testing.T) {
	endpoint, _ := approvingGateway(t, "bob")
	home := filepath.Join(privateHome(t), "garden")
	_, err := Login(t.Context(), home, endpoint, "alice", "cli", "", func(LoginConfirmation) {}, unexpectedAnswer(t), unexpectedPassphrase(t))
	if err == nil || !strings.Contains(err.Error(), "the gateway approved bob; the requested identity is alice") {
		t.Fatalf("approval under another name: %v", err)
	}
	if _, err := os.Lstat(home); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("login created a home: %v", err)
	}
}

// Ctrl-C on a real terminal must stop a login that is blocked reading the answer.
func TestReadLoginAnswerStopsOnTerminalInterrupt(t *testing.T) {
	if os.Getenv("GARDEN_ANSWER_CHILD") == "1" {
		ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt)
		defer stop()
		tty, err := os.OpenFile("/dev/tty", os.O_RDWR, 0)
		if err != nil {
			os.Exit(3)
		}
		line, err := ReadLoginAnswer(ctx, tty, tty, "answer: ")
		if err != nil || line != "first" {
			os.Exit(4)
		}
		_, err = ReadLoginAnswer(ctx, tty, tty, "again: ")
		_ = tty.Close()
		if errors.Is(err, context.Canceled) {
			os.Exit(7)
		}
		os.Exit(5)
	}
	master, slave := openPTY(t)
	defer master.Close()
	defer slave.Close()
	child := exec.Command(os.Args[0], "-test.run=^TestReadLoginAnswerStopsOnTerminalInterrupt$")
	child.Env = append(os.Environ(), "GARDEN_ANSWER_CHILD=1")
	child.Stdin, child.Stdout, child.Stderr = slave, slave, slave
	child.SysProcAttr = &syscall.SysProcAttr{Setsid: true, Setctty: true, Ctty: 0}
	if err := child.Start(); err != nil {
		t.Fatal(err)
	}
	kill := time.AfterFunc(10*time.Second, func() { _ = child.Process.Kill() })
	defer kill.Stop()
	go func() {
		var seen strings.Builder
		buf := make([]byte, 256)
		sent := 0
		for {
			n, err := master.Read(buf)
			if err != nil {
				return
			}
			seen.Write(buf[:n])
			if sent == 0 && strings.Contains(seen.String(), "answer: ") {
				sent++
				_, _ = master.WriteString("first\n")
			}
			if sent == 1 && strings.Contains(seen.String(), "again: ") {
				sent++
				_, _ = master.WriteString("\x03")
			}
		}
	}()
	if err := child.Wait(); err == nil || err.Error() != "exit status 7" {
		t.Fatalf("interrupted answer prompt exited with %v, want status 7", err)
	}
}

func TestLoginChecksCADigestBeforePosting(t *testing.T) {
	ca, der, key := joinCA(t)
	otherCA, otherDER, _ := joinCA(t)
	digest, other := invite.CADigest(ca), invite.CADigest(otherCA)
	var pairs []string
	for i := 0; i < len(digest); i += 2 {
		pairs = append(pairs, strings.ToUpper(digest[i:i+2]))
	}
	const mismatch = "does not match the given CA digest"
	for _, tc := range []struct {
		name, digest string
		homeCA       []byte
		wantPosts    int32
		wantErr      string
	}{
		{"match", digest, nil, 1, "denied or has expired"},
		{"openssl form", strings.Join(pairs, ":"), nil, 1, "denied or has expired"},
		{"match with home pin", digest, der, 1, "denied or has expired"},
		{"mismatch", other, nil, 0, mismatch},
		{"mismatch with home pin", other, der, 0, mismatch},
		{"home pin mismatch", digest, otherDER, 0, "a different certificate"},
		{"short", digest[:62], nil, 0, "64 hex digits"},
		{"not hex", digest[:63] + "g", nil, 0, "64 hex digits"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var posts atomic.Int32
			joinGateway(t, joinServerCert(t, ca, key, der, joinTestHost), func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/login" {
					posts.Add(1)
					respondLoginStart(t, w, r)
					return
				}
				w.WriteHeader(http.StatusGone)
			})
			home := filepath.Join(privateHome(t), "garden")
			if tc.homeCA != nil {
				joinWriteHome(t, home, tc.homeCA, joinTestInstance, "")
			}
			_, err := Login(t.Context(), home, joinCode(der).Endpoint, "alice", "opencode", tc.digest, func(LoginConfirmation) {}, unexpectedAnswer(t), unexpectedPassphrase(t))
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) || posts.Load() != tc.wantPosts {
				t.Fatalf("CA digest check: %d POSTs, error %v", posts.Load(), err)
			}
		})
	}
}

func TestLoginExplainsAnOlderGateway(t *testing.T) {
	ca, der, key := joinCA(t)
	joinGateway(t, joinServerCert(t, ca, key, der, joinTestHost), func(w http.ResponseWriter, r *http.Request) {
		// The refusal of a v3.2.0 gateway, whose strict decoder does not know the protocol field.
		w.WriteHeader(http.StatusBadRequest)
		_, _ = io.WriteString(w, `{"code":"invalid_request","message":"expected public_key and harness"}`+"\n")
	})
	home := filepath.Join(privateHome(t), "garden")
	_, err := Login(t.Context(), home, joinCode(der).Endpoint, "alice", "opencode", "", unexpectedLoginConfirmation(t), unexpectedAnswer(t), unexpectedPassphrase(t))
	if err == nil || !strings.Contains(err.Error(), "older Garden release without answer codes; ask its operator to upgrade and restart it") {
		t.Fatalf("older gateway: %v", err)
	}
}
