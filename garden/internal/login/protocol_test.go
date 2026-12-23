package login

import (
	"bytes"
	"crypto/ecdh"
	"encoding/hex"
	"strings"
	"testing"
	"time"

	"github.com/veridian69/cairn/garden/internal/invite"
)

func vectorKey(t *testing.T, value string) *ecdh.PrivateKey {
	t.Helper()
	raw, err := hex.DecodeString(value)
	if err != nil {
		t.Fatal(err)
	}
	key, err := ecdh.X25519().NewPrivateKey(raw)
	if err != nil {
		t.Fatal(err)
	}
	return key
}

func TestConfirmationCodeVectors(t *testing.T) {
	// RFC 7748 X25519 test keys.
	alice := vectorKey(t, "77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a").PublicKey()
	bob := vectorKey(t, "5dab087e624a8a4b79e17f8b83800ee66f3bb1292618b6fd1c2f8b27ff88e0eb").PublicKey()
	cases := []struct {
		key    *ecdh.PublicKey
		digest string
		name   string
		want   string
	}{
		{alice, strings.Repeat("00", 32), "zen", "MYDW-ZHXZ-7KGZ"},
		{bob, strings.Repeat("00", 32), "zen", "CY2X-PAP1-2AKR"},
		{alice, strings.Repeat("01", 32), "zen", "0MG8-VDH9-JJYQ"},
		{alice, strings.Repeat("00", 32), "alice", "DV3T-GQ36-QZ5Y"},
	}
	for _, tc := range cases {
		if got := ConfirmationCode(tc.key, tc.digest, tc.name); got != tc.want {
			t.Errorf("code = %s, want %s", got, tc.want)
		}
		plain := strings.ToLower(strings.ReplaceAll(tc.want, "-", ""))
		for _, raw := range []string{plain, plain[:3] + "-" + plain[3:], tc.want} {
			if got, err := ParseCode(raw); err != nil || got != tc.want {
				t.Errorf("parse %q = %s, %v", raw, got, err)
			}
		}
	}
	for _, invalid := range []string{"", "0123-4567-89IO", "0123-4567-89A", "0123-4567-89ABC"} {
		if _, err := ParseCode(invalid); err == nil {
			t.Errorf("accepted invalid code %q", invalid)
		}
	}
}

func TestLoginSecretBindsBothKeysAndCA(t *testing.T) {
	client := vectorKey(t, strings.Repeat("11", 32))
	gateway := vectorKey(t, strings.Repeat("22", 32))
	otherClient := vectorKey(t, strings.Repeat("33", 32))
	digest, otherDigest := strings.Repeat("ab", 32), strings.Repeat("cd", 32)
	secret, err := Secret(gateway, client.PublicKey(), client.PublicKey(), gateway.PublicKey(), digest)
	if err != nil {
		t.Fatal(err)
	}
	if want := "c55b7b801365e6927ee95db77c8171f76b84c3b426f06b31003e09677a15429c"; hex.EncodeToString(secret) != want {
		t.Fatalf("seal key = %x, want %s", secret, want)
	}
	answer, err := AnswerCode(secret)
	if err != nil || answer != "YXAJ-XRYN-886J" {
		t.Fatalf("answer code = %s, %v", answer, err)
	}
	token := "cairn1.login-vector-token"
	now := time.Now()
	record, err := invite.SealLogin(secret, token, "alice", "opencode", "principal", now.Add(time.Minute))
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name    string
		private *ecdh.PrivateKey
		digest  string
		opens   bool
	}{
		{"client", client, digest, true},
		{"different CA", client, otherDigest, false},
		{"different client", otherClient, digest, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			derived, err := Secret(tc.private, gateway.PublicKey(), tc.private.PublicKey(), gateway.PublicKey(), tc.digest)
			if err != nil {
				t.Fatal(err)
			}
			if got, err := AnswerCode(derived); err != nil || (got == answer) != tc.opens {
				t.Fatalf("answer code = %s, %v; the original is %s", got, err, answer)
			}
			got, err := record.Open(derived, now)
			if tc.opens {
				if !bytes.Equal(secret, derived) || err != nil || got != token {
					t.Fatalf("correct client could not open its record: %v", err)
				}
			} else if err == nil || got != "" {
				t.Fatal("the wrong key or CA opened an approval")
			}
		})
	}
}
