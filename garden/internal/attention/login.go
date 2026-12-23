package attention

import (
	"bytes"
	"context"
	"crypto/ecdh"
	"crypto/rand"
	"crypto/subtle"
	"crypto/tls"
	"crypto/x509"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/veridian69/cairn/garden/internal/identityseal"
	"github.com/veridian69/cairn/garden/internal/invite"
	"github.com/veridian69/cairn/garden/internal/login"
)

const loginPollInterval = 5 * time.Second

// loginAnswerAttempts limits well-formed wrong answers. It serves usability: the answer guards
// against an impostor gateway, not against the person at the prompt.
const loginAnswerAttempts = 3

const loginAnswerPrompt = "The gateway reports an approval. Type the answer code the operator reads to you. " +
	"If the operator did not approve this login, press Ctrl-C.\nAnswer code: "

// olderGatewayRefusal is what a gateway without answer codes replies to the protocol field.
const olderGatewayRefusal = "expected public_key and harness"

// LoginConfirmation holds the code the requester reads out to the gateway operator.
type LoginConfirmation struct {
	Code      string
	CADigest  string
	Harness   string
	ExpiresAt time.Time
}

// Login requests an identity and installs the approved credential in dir. The fresh private key
// stays in this process. The answer callback shows a prompt and reads one line. Only the operator's
// answer code proves that the approval came from the operator's gateway, so nothing is written, and
// the passphrase callback for a cli identity does not run, until it matches. A non-empty caDigest
// pins the gateway's CA.
func Login(ctx context.Context, dir, endpoint, name, harness, caDigest string, show func(LoginConfirmation), answer func(context.Context, string) (string, error), passphrase func(string) ([]byte, error)) (JoinResult, error) {
	if err := invite.CheckEndpoint(endpoint); err != nil {
		return JoinResult{}, err
	}
	if harness == "" {
		return JoinResult{}, errors.New("specify a Garden login harness")
	}
	if _, err := invite.CheckName(name); err != nil {
		return JoinResult{}, err
	}
	if caDigest != "" {
		var err error
		if caDigest, err = parseCADigest(caDigest); err != nil {
			return JoinResult{}, err
		}
	}
	pinned, err := loginPreflight(dir, endpoint, name, harness)
	if err != nil {
		return JoinResult{}, err
	}
	key, err := ecdh.X25519().GenerateKey(rand.Reader)
	if err != nil {
		return JoinResult{}, err
	}
	u, _ := url.Parse(endpoint)
	host, origin := u.Hostname(), u.Scheme+"://"+u.Host
	latest := time.Now().Add(login.Lifetime)
	started, ca, err := startLogin(ctx, host, origin, harness, key.PublicKey(), pinned, caDigest)
	if err != nil {
		return JoinResult{}, err
	}
	deadline := started.ExpiresAt
	if deadline.After(latest) {
		deadline = latest
	}
	if !time.Now().Before(deadline) {
		return JoinResult{}, errors.New("the Garden login request has expired")
	}
	digest := invite.CADigest(ca)
	show(LoginConfirmation{Code: login.ConfirmationCode(key.PublicKey(), digest, name), CADigest: digest, Harness: harness, ExpiresAt: deadline})

	waitCtx, cancel := context.WithDeadline(ctx, deadline)
	defer cancel()
	response, err := collectLogin(waitCtx, host, origin, digest, started.RequestID)
	if err != nil {
		if ctx.Err() != nil {
			return JoinResult{}, ctx.Err()
		}
		if errors.Is(waitCtx.Err(), context.DeadlineExceeded) {
			return JoinResult{}, errors.New("the Garden login request has expired")
		}
		return JoinResult{}, err
	}
	enrolled, wantAnswer, err := openLogin(response, key, digest, harness)
	if err != nil {
		return JoinResult{}, err
	}
	if enrolled.Name != name {
		return JoinResult{}, fmt.Errorf("the gateway approved %s; the requested identity is %s", enrolled.Name, name)
	}
	if err := checkLoginAnswer(ctx, wantAnswer, name, answer); err != nil {
		return JoinResult{}, err
	}

	if enrolled.Harness == "cli" {
		phrase, err := passphrase(enrolled.Name)
		defer clear(phrase)
		if err != nil {
			return JoinResult{}, fmt.Errorf("passphrase for the cli identity: %w", err)
		}
		sealed, err := identityseal.Seal(enrolled.Name, enrolled.Token, phrase)
		if err != nil {
			return JoinResult{}, fmt.Errorf("seal the cli identity: %w", err)
		}
		enrolled.Token = ""
		enrolled.SealedIdentity = string(sealed)
	}
	return withJoinHome(dir, endpoint, loginInstallError, func(root *os.Root, result JoinResult, existing *Home) (JoinResult, error) {
		if err := joinCheckCA(root, existing != nil, ca.Raw); err != nil {
			return result, err
		}
		return installJoinedIdentity(root, result, existing, endpoint, enrolled, ca.Raw, loginInstallError)
	})
}

func loginInstallError(err error) error { return err }

// checkLoginAnswer asks for the operator's answer code. It has no deadline: the approval is already
// fixed, so waiting gives a gateway nothing.
func checkLoginAnswer(ctx context.Context, want, name string, answer func(context.Context, string) (string, error)) error {
	refuse := func(err error) error {
		return fmt.Errorf("%w; nothing was installed. Tell the operator: if they approved a login for %s, its credential must be replaced with --reissue", err, name)
	}
	prompt := loginAnswerPrompt
	for wrong := 0; ; {
		raw, err := answer(ctx, prompt)
		if ctx.Err() != nil {
			return refuse(fmt.Errorf("the login was stopped: %w", ctx.Err()))
		}
		if err != nil {
			return refuse(fmt.Errorf("cannot read the answer code: %w", err))
		}
		got, err := login.ParseCode(raw)
		if err != nil {
			prompt = "An answer code has 12 characters. Type it again: "
			continue
		}
		if subtle.ConstantTimeCompare([]byte(got), []byte(want)) == 1 {
			return nil
		}
		if wrong++; wrong == loginAnswerAttempts {
			return refuse(errors.New("the answer code does not match"))
		}
		prompt = "That answer code does not match. Type it again: "
	}
}

// ReadLoginAnswer writes prompt to out and reads one line from in. It returns when ctx ends, even
// if the read is still blocked; the caller is then expected to exit.
func ReadLoginAnswer(ctx context.Context, in io.Reader, out io.Writer, prompt string) (string, error) {
	fmt.Fprint(out, prompt)
	type reply struct {
		line []byte
		err  error
	}
	done := make(chan reply, 1)
	go func() {
		line, err := readLine(in)
		done <- reply{line, err}
	}()
	select {
	case <-ctx.Done():
		return "", ctx.Err()
	case got := <-done:
		return string(got.line), got.err
	}
}

// parseCADigest canonicalises a SHA-256 fingerprint, with or without the colons openssl prints.
func parseCADigest(raw string) (string, error) {
	digest := strings.ToLower(strings.ReplaceAll(raw, ":", ""))
	if len(digest) != 64 || strings.Trim(digest, "0123456789abcdef") != "" {
		return "", errors.New("the CA digest must be a SHA-256 fingerprint of 64 hex digits")
	}
	return digest, nil
}

// loginPreflight reads the home without creating it or holding a lock while approval is pending.
// The installer repeats these checks under the home lock using the approved identity.
func loginPreflight(dir, endpoint, name, harness string) ([]byte, error) {
	dst, err := filepath.Abs(dir)
	if err != nil {
		return nil, errors.New("invalid Garden home")
	}
	root, err := existingHome(dst)
	if err != nil || root == nil {
		return nil, err
	}
	defer closeRoot(root)
	existing, err := joinPreflight(root, dst, endpoint)
	if err != nil {
		return nil, err
	}
	token, sealed, err := identityFiles(root, name)
	if err != nil {
		return nil, err
	}
	if token || sealed {
		return nil, fmt.Errorf("identity %s is already in this home", name)
	}
	if existing != nil {
		if _, err := defaultsUpdate(root, harness, name); err != nil {
			return nil, err
		}
	}
	current, exists, err := rootReadFile(root, joinCAFile, 64*1024, false)
	if err != nil {
		return nil, err
	}
	if !exists {
		if existing != nil {
			return nil, fmt.Errorf("garden.json names %s, which is missing", joinCAFile)
		}
		return nil, nil
	}
	block, _ := pem.Decode(current)
	if block == nil || !sameCertificate(current, block.Bytes) {
		return nil, fmt.Errorf("%s must hold one CA certificate", joinCAFile)
	}
	if cert, err := x509.ParseCertificate(block.Bytes); err != nil || !cert.IsCA {
		return nil, fmt.Errorf("%s must hold one CA certificate", joinCAFile)
	}
	return block.Bytes, nil
}

func startLogin(ctx context.Context, host, origin, harness string, key *ecdh.PublicKey, pinned []byte, caDigest string) (login.StartResponse, *x509.Certificate, error) {
	var started login.StartResponse
	// A fresh transport with keep-alives disabled verifies TLS before sending the public key.
	// With the CA fixed before the gateway learns that key, matching the 60-bit code is a
	// second-preimage problem. Derive the code from the connection that actually carried the POST.
	client := newEnrolmentHTTPClient(host, func(state tls.ConnectionState) error {
		ca, err := invite.PinPeerCA(state.PeerCertificates, host)
		if err == nil && pinned != nil && !ca.Equal(&x509.Certificate{Raw: pinned}) {
			return fmt.Errorf("%s is a different certificate from the gateway's CA", joinCAFile)
		}
		if err == nil && caDigest != "" && invite.CADigest(ca) != caDigest {
			return errors.New("the gateway's CA does not match the given CA digest")
		}
		return err
	})
	reply, err := postEnrolment(ctx, client, origin+"/login", login.StartRequest{Protocol: login.Protocol, PublicKey: login.EncodeKey(key), Harness: harness})
	if err != nil {
		return started, nil, fmt.Errorf("cannot request a Garden login: %w", err)
	}
	defer reply.Body.Close()
	var refusal struct {
		Code    string `json:"code"`
		Message string `json:"message"`
	}
	switch reply.StatusCode {
	case http.StatusOK, http.StatusBadRequest:
		var raw bytes.Buffer
		if err := decodeEnrolmentReply(io.TeeReader(reply.Body, &raw), &started); err != nil {
			if reply.StatusCode == http.StatusBadRequest && decodeEnrolmentReply(&raw, &refusal) == nil && refusal.Message == olderGatewayRefusal {
				return started, nil, errors.New("this gateway runs an older Garden release without answer codes; ask its operator to upgrade and restart it")
			}
			return started, nil, fmt.Errorf("invalid login reply: %w", err)
		}
		if len(started.Harnesses) == 0 || started.NameRule == "" {
			return started, nil, errors.New("the gateway did not describe its Garden login rules")
		}
		if !slices.Contains(started.Harnesses, harness) {
			return started, nil, fmt.Errorf("the gateway does not accept the requested harness (this client supports %s)", strings.Join(invite.Harnesses, ", "))
		}
		if reply.StatusCode != http.StatusOK || started.RequestID != login.RequestID(key) || started.ExpiresAt.IsZero() {
			return started, nil, errors.New("the gateway returned an invalid login request identifier or expiry")
		}
	case http.StatusConflict:
		if decodeEnrolmentReply(reply.Body, &refusal) == nil {
			switch refusal.Code {
			case "queue_full":
				return started, nil, login.ErrFull
			case "source_full":
				return started, nil, login.ErrSourceFull
			}
		}
		return started, nil, errors.New("the gateway already has a conflicting request for this key")
	case http.StatusNotFound:
		return started, nil, errors.New("the gateway does not offer Garden login")
	case http.StatusTooManyRequests:
		return started, nil, errors.New("the gateway is limiting new Garden logins; try again shortly")
	default:
		return started, nil, fmt.Errorf("the gateway refused the Garden login (HTTP %d)", reply.StatusCode)
	}
	ca, err := invite.PinPeerCA(reply.TLS.PeerCertificates, host)
	return started, ca, err
}

var errLoginPin = errors.New("the gateway's TLS certificate no longer matches the CA seen at the start of login")

func collectLogin(ctx context.Context, host, origin, digest, id string) (login.CollectResponse, error) {
	client := newEnrolmentHTTPClient(host, func(state tls.ConnectionState) error {
		if _, err := verifyPinnedChain(state.PeerCertificates, digest, host); err != nil {
			return errLoginPin
		}
		return nil
	})
	for {
		response, pending, err := pollLogin(ctx, client, origin, id)
		if err != nil || !pending {
			return response, err
		}
		timer := time.NewTimer(loginPollInterval)
		select {
		case <-ctx.Done():
			timer.Stop()
			return login.CollectResponse{}, ctx.Err()
		case <-timer.C:
		}
	}
}

func pollLogin(ctx context.Context, client *http.Client, origin, id string) (login.CollectResponse, bool, error) {
	var response login.CollectResponse
	reply, err := postEnrolment(ctx, client, origin+"/login/collect", login.CollectRequest{RequestID: id})
	if err != nil {
		if errors.Is(err, errLoginPin) || ctx.Err() != nil {
			return response, false, err
		}
		return response, true, nil
	}
	defer reply.Body.Close()
	switch reply.StatusCode {
	case http.StatusOK:
		if err := decodeEnrolmentReply(reply.Body, &response); err != nil {
			return response, false, fmt.Errorf("invalid login collection reply: %w", err)
		}
		if response.Status != login.Pending && response.Status != login.Approved {
			return response, false, errors.New("the gateway returned an unknown Garden login state")
		}
		return response, response.Status == login.Pending, nil
	case http.StatusGone:
		return response, false, login.ErrMissing
	case http.StatusTooManyRequests, http.StatusServiceUnavailable:
		return response, true, nil
	default:
		return response, false, fmt.Errorf("the gateway refused login collection (HTTP %d)", reply.StatusCode)
	}
}

// openLogin opens the approval and returns the answer code that its gateway's operator holds.
func openLogin(response login.CollectResponse, key *ecdh.PrivateKey, digest, harness string) (invite.EnrolResponse, string, error) {
	record := response.Record
	if record == nil || response.Scope == nil || record.Name != response.Name || record.Harness != harness || response.Harness != harness {
		return invite.EnrolResponse{}, "", errors.New("the gateway returned an invalid login approval")
	}
	_, err := invite.CheckName(record.Name)
	if err != nil {
		return invite.EnrolResponse{}, "", errors.New("the gateway returned an invalid identity name")
	}
	wantPayload := invite.PayloadToken
	if harness == "cli" {
		wantPayload = invite.PayloadLoginCLI
	}
	if record.Payload != wantPayload {
		return invite.EnrolResponse{}, "", errors.New("the gateway returned an invalid login credential type")
	}
	peer, err := login.DecodeKey(response.PublicKey)
	if err != nil {
		return invite.EnrolResponse{}, "", errors.New("the gateway returned an invalid login public key")
	}
	secret, err := login.Secret(key, peer, key.PublicKey(), peer, digest)
	if err != nil {
		return invite.EnrolResponse{}, "", errors.New("the gateway returned an invalid login public key")
	}
	defer clear(secret)
	token, err := record.Open(secret, time.Now())
	if err != nil {
		return invite.EnrolResponse{}, "", fmt.Errorf("cannot open the Garden login approval: %w", err)
	}
	answer, err := login.AnswerCode(secret)
	if err != nil {
		return invite.EnrolResponse{}, "", fmt.Errorf("derive the login answer code: %w", err)
	}
	return invite.EnrolResponse{Name: response.Name, Harness: harness, Token: token, InstanceID: response.InstanceID,
		Scope: *response.Scope, Classification: response.Classification}, answer, nil
}
