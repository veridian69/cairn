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
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/veridian69/cairn/garden/internal/invite"
	"github.com/veridian69/cairn/garden/internal/login"
)

func respondLoginStart(t *testing.T, w http.ResponseWriter, r *http.Request) *ecdh.PublicKey {
	t.Helper()
	var req login.StartRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.Harness != "opencode" {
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
	_, err := Login(ctx, home, joinCode(interceptorDER).Endpoint, "alice", "opencode", func(info LoginConfirmation) {
		shown = info
		key := <-clientPub
		clientPub <- key
		realCode := login.ConfirmationCode(key, invite.CADigest(realCA))
		if info.Code == realCode || info.Code != login.ConfirmationCode(key, invite.CADigest(interceptorCA)) {
			t.Error("the requester did not show a distinct code for the CA it saw")
		}
	}, unexpectedPassphrase(t))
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
	_, err := Login(ctx, home, joinCode(firstDER).Endpoint, "alice", "opencode", func(info LoginConfirmation) {
		key := <-firstKeySeen
		digest := invite.CADigest(firstCA)
		if info.CADigest != digest || key == nil || info.Code != login.ConfirmationCode(key, digest) {
			t.Error("the confirmation did not bind the POST's public key to its connection's CA")
		}
		rotated.Store(true)
	}, unexpectedPassphrase(t))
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
	_, err := Login(ctx, home, joinCode(der).Endpoint, "alice", "opencode", func(LoginConfirmation) {}, unexpectedPassphrase(t))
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
			_, err := Login(t.Context(), home, endpoint, "alice", "opencode", unexpectedLoginConfirmation(t), unexpectedPassphrase(t))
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
			_, err := Login(t.Context(), home, joinCode(pinnedDER).Endpoint, "alice", "opencode", func(info LoginConfirmation) {
				if info.CADigest != invite.CADigest(pinnedCA) {
					t.Error("the confirmation used a different CA")
				}
			}, unexpectedPassphrase(t))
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
