// Package login implements the Garden approval protocol and its shared request store.
package login

import (
	"crypto/ecdh"
	"crypto/hkdf"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"strings"
	"time"

	"github.com/veridian69/cairn/garden/internal/gardenauth"
	"github.com/veridian69/cairn/garden/internal/invite"
)

const crockford = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

// Protocol is the login version that a client sends and a gateway requires. Version 2 binds the
// agreed name into the confirmation code and has the requester type the operator's answer code.
const Protocol = 2

// ConfirmationCode displays the first 60 bits of a digest binding a client key to the gateway CA
// and the agreed name. The name comes last because only its length varies.
func ConfirmationCode(clientKey *ecdh.PublicKey, caDigest, name string) string {
	digest := sha256.Sum256([]byte("garden-login-code-v2\x00" + string(clientKey.Bytes()) + caDigest + name))
	return formatCode(digest[:])
}

// AnswerCode derives the code that the operator reads back to the requester from the login secret.
// The record ID and the seal key use other labels, so neither reveals it.
func AnswerCode(secret []byte) (string, error) {
	raw, err := hkdf.Key(sha256.New, secret, nil, "garden-login-answer-v1", 8)
	if err != nil {
		return "", err
	}
	return formatCode(raw), nil
}

// formatCode displays the first 60 bits of digest, which must hold at least 8 bytes.
func formatCode(digest []byte) string {
	var code [14]byte
	for i, j := 0, 0; i < 12; i++ {
		if i == 4 || i == 8 {
			code[j] = '-'
			j++
		}
		bit := i * 5
		pair := uint16(digest[bit/8])<<8 | uint16(digest[bit/8+1])
		code[j] = crockford[(pair>>(11-bit%8))&31]
		j++
	}
	return string(code[:])
}

// ParseCode canonicalises a typed confirmation or answer code for comparison.
func ParseCode(raw string) (string, error) {
	code := strings.ToUpper(strings.ReplaceAll(raw, "-", ""))
	if len(code) != 12 || strings.Trim(code, crockford) != "" {
		return "", errors.New("expected a 12-character Garden login code")
	}
	return code[:4] + "-" + code[4:8] + "-" + code[8:], nil
}

// RequestID derives the request file name from the client public key.
func RequestID(key *ecdh.PublicKey) string {
	sum := sha256.Sum256(append([]byte("garden-login-request-v1\x00"), key.Bytes()...))
	return hex.EncodeToString(sum[:])
}

func validID(id string) bool {
	return len(id) == 64 && strings.Trim(id, "0123456789abcdef") == ""
}

// EncodeKey encodes a public key in the login wire format.
func EncodeKey(key *ecdh.PublicKey) string {
	return base64.RawURLEncoding.EncodeToString(key.Bytes())
}

// DecodeKey reads a canonical X25519 public key from the wire.
func DecodeKey(encoded string) (*ecdh.PublicKey, error) {
	if len(encoded) != base64.RawURLEncoding.EncodedLen(32) {
		return nil, errors.New("public_key must be a 32-byte X25519 key in unpadded base64url")
	}
	raw, err := base64.RawURLEncoding.Strict().DecodeString(encoded)
	if err != nil || base64.RawURLEncoding.EncodeToString(raw) != encoded {
		return nil, errors.New("public_key must be a 32-byte X25519 key in unpadded base64url")
	}
	return ecdh.X25519().NewPublicKey(raw)
}

// ValidateClientKey rejects low-order inputs before an operator can approve them.
func ValidateClientKey(key *ecdh.PublicKey) error {
	// A fixed scalar is enough to detect the all-zero shared secret. This check derives no key
	// material used by the protocol and need not consume randomness from an anonymous request.
	probe, err := ecdh.X25519().NewPrivateKey(make([]byte, 32))
	if err != nil {
		return err
	}
	if _, err := probe.ECDH(key); err != nil {
		return errors.New("invalid X25519 public key")
	}
	return nil
}

// Secret derives a seal key from ECDH, binding both ordered public keys and the CA digest.
func Secret(private *ecdh.PrivateKey, peer *ecdh.PublicKey, clientKey, gatewayKey *ecdh.PublicKey, caDigest string) ([]byte, error) {
	shared, err := private.ECDH(peer)
	if err != nil {
		return nil, err
	}
	defer clear(shared)
	info := "garden-login-seal-v1\x00" + string(clientKey.Bytes()) + string(gatewayKey.Bytes()) + caDigest
	return hkdf.Key(sha256.New, shared, nil, info, 32)
}

// StartRequest is the body of POST /login.
type StartRequest struct {
	Protocol  int    `json:"protocol"`
	PublicKey string `json:"public_key"`
	Harness   string `json:"harness"`
}

// StartResponse identifies a waiting request and describes the gateway's rules.
type StartResponse struct {
	RequestID string    `json:"request_id,omitempty"`
	ExpiresAt time.Time `json:"expires_at,omitzero"`
	Harnesses []string  `json:"harnesses"`
	NameRule  string    `json:"name_rule"`
}

// CollectRequest is the body of POST /login/collect.
type CollectRequest struct {
	RequestID string `json:"request_id"`
}

const (
	// Pending reports a request that is waiting for an approval or a reload.
	Pending = "pending"
	// Approved reports a sealed credential ready to be collected.
	Approved = "approved"
)

// CollectResponse carries the sealed approval and the gateway binding when ready.
type CollectResponse struct {
	Status         string            `json:"status"`
	PublicKey      string            `json:"public_key,omitempty"`
	Record         *invite.Record    `json:"record,omitempty"`
	Name           string            `json:"name,omitempty"`
	Harness        string            `json:"harness,omitempty"`
	InstanceID     string            `json:"instance_id,omitempty"`
	Scope          *gardenauth.Scope `json:"scope,omitempty"`
	Classification string            `json:"classification,omitempty"`
}
