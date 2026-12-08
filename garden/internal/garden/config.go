package garden

import (
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/netip"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"strings"

	"github.com/google/uuid"
	"github.com/veridian69/cairn/garden/internal/gardenauth"
	"github.com/veridian69/cairn/garden/internal/invite"
)

// Config binds a single daemon and storage directory to Cairn authority.
type Config struct {
	// PublicEndpoint restricts HTTP Host to the advertised authority, including
	// when a reverse proxy or kubectl port-forward connects through loopback.
	PublicEndpoint string            `json:"public_endpoint,omitempty"`
	Listen         string            `json:"listen"`
	DataDir        string            `json:"data_dir"`
	DaemonURLFile  string            `json:"daemon_url_file"`
	TLSCertFile    string            `json:"tls_cert_file,omitempty"`
	TLSKeyFile     string            `json:"tls_key_file,omitempty"`
	Auth           gardenauth.Config `json:"auth"`
	Principals     map[string]string `json:"principals"`
	// InvitesDir holds sealed invites that POST /enrol redeems; empty disables enrolment.
	InvitesDir string `json:"invites_dir,omitempty"`
	// LoginsDir holds approval requests and sealed credentials; empty disables login.
	LoginsDir string `json:"logins_dir,omitempty"`
	// LoopGuard bounds agent-to-agent attention; zero fields take the defaults.
	LoopGuard LoopGuard `json:"loop_guard,omitempty"`
	// Version is the build's release version, reported as the MCP server
	// version. It is set by the command, never read from configuration.
	Version string `json:"-"`
}

// LoadConfig reads bounded JSON and rejects unknown fields or trailing values.
func LoadConfig(path string) (Config, error) {
	f, err := os.Open(path)
	if err != nil {
		return Config{}, err
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, 128*1024+1))
	if err != nil || len(data) > 128*1024 {
		return Config{}, errors.New("invalid or oversized Garden configuration")
	}
	if err = checkJSON(data, reflect.TypeOf(Config{})); err != nil {
		return Config{}, errors.New("ambiguous Garden configuration JSON")
	}
	var cfg Config
	dec := json.NewDecoder(strings.NewReader(string(data)))
	dec.DisallowUnknownFields()
	if err = dec.Decode(&cfg); err != nil {
		return Config{}, errors.New("invalid Garden configuration JSON")
	}
	if dec.Decode(&struct{}{}) != io.EOF {
		return Config{}, errors.New("trailing Garden configuration JSON")
	}
	return cfg, cfg.validate()
}

// LoopGuard limits how far agents can keep messaging each other without a human.
type LoopGuard struct {
	// ThreadDepth is the maximum reply_to chain depth; a root message is depth 1.
	ThreadDepth int `json:"thread_depth,omitempty"`
	// PairRate is the maximum attention requests between one unordered pair per window.
	PairRate int `json:"pair_rate,omitempty"`
	// PairWindowSeconds is the rolling window for PairRate.
	PairWindowSeconds int `json:"pair_window_seconds,omitempty"`
}

// resolved fills zero fields with the defaults: depth 30, pair rate 20 per 10 minutes.
func (g LoopGuard) resolved() LoopGuard {
	if g.ThreadDepth == 0 {
		g.ThreadDepth = 30
	}
	if g.PairRate == 0 {
		g.PairRate = 20
	}
	if g.PairWindowSeconds == 0 {
		g.PairWindowSeconds = 600
	}
	return g
}

var participantName = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$`)

func canonicalUUID(s string) bool {
	u, err := uuid.Parse(s)
	return err == nil && u.String() == s && u != uuid.Nil
}
func (c Config) validate() error {
	if c.PublicEndpoint != "" {
		if _, _, _, err := endpointAuthority(c.PublicEndpoint); err != nil {
			return err
		}
	}
	host, _, err := net.SplitHostPort(c.Listen)
	if err != nil {
		return errors.New("Garden listen must be host:port")
	}
	if (c.TLSCertFile == "") != (c.TLSKeyFile == "") {
		return errors.New("both TLS certificate and key are required")
	}
	if c.TLSCertFile == "" {
		addr, e := netip.ParseAddr(host)
		if e != nil || !addr.IsLoopback() {
			return errors.New("plain HTTP requires numeric loopback listen address")
		}
	}
	if !filepath.IsAbs(c.DataDir) || !filepath.IsAbs(c.DaemonURLFile) {
		return errors.New("Garden data_dir and daemon_url_file must be absolute")
	}
	// Existence is checked per request, so a missing directory answers 503 rather than blocking start.
	if c.InvitesDir != "" && !filepath.IsAbs(c.InvitesDir) {
		return errors.New("Garden invites_dir must be absolute")
	}
	if c.LoginsDir != "" {
		if !filepath.IsAbs(c.LoginsDir) {
			return errors.New("Garden logins_dir must be absolute")
		}
		if invite.CheckEndpoint(c.PublicEndpoint) != nil || c.TLSCertFile == "" {
			return errors.New("Garden logins_dir requires an HTTPS public_endpoint ending in /mcp and a TLS certificate chain")
		}
	}
	if len(c.Principals) == 0 || len(c.Principals) > 1000 {
		return errors.New("Garden requires 1..1000 principals")
	}
	if g := c.LoopGuard; g.ThreadDepth < 0 || g.ThreadDepth > 1000 || g.PairRate < 0 || g.PairRate > 10000 || g.PairWindowSeconds < 0 || g.PairWindowSeconds > 86400 {
		return errors.New("invalid Garden loop guard limits")
	}
	names := map[string]bool{}
	for id, name := range c.Principals {
		if !canonicalUUID(id) || !participantName.MatchString(name) || names[name] {
			return errors.New("invalid or duplicate Garden principal mapping")
		}
		names[name] = true
	}
	_, err = gardenauth.New(c.Auth)
	return err
}
