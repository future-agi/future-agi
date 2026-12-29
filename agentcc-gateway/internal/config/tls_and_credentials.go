package config

import (
	"crypto/tls"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"strconv"
	"strings"
	"time"

	"gopkg.in/yaml.v3"
)

// SecurityHeadersConfig sets the baseline response headers: nosniff, frame
// DENY, no-referrer and a CSP that loads nothing on every response, and
// Strict-Transport-Security on requests that arrived over HTTPS.
type SecurityHeadersConfig struct {
	Enabled               *bool         `yaml:"enabled" json:"enabled,omitempty"`
	HSTSMaxAge            time.Duration `yaml:"hsts_max_age" json:"hsts_max_age"`
	HSTSIncludeSubdomains bool          `yaml:"hsts_include_subdomains" json:"hsts_include_subdomains"`
	HSTSPreload           bool          `yaml:"hsts_preload" json:"hsts_preload"`
}

// Security header defaults and limits.
const (
	DefaultHSTSMaxAge    = 365 * 24 * time.Hour
	MinHSTSPreloadMaxAge = 365 * 24 * time.Hour
)

// On reports whether the security headers are sent.
func (s SecurityHeadersConfig) On() bool { return s.Enabled == nil || *s.Enabled }

// ServerTLSConfig is the gateway's own HTTPS listener.
type ServerTLSConfig struct {
	Enabled        bool          `yaml:"enabled" json:"enabled"`
	Port           int           `yaml:"port" json:"port"`
	CertFile       string        `yaml:"cert_file" json:"cert_file"`
	KeyFile        string        `yaml:"key_file" json:"key_file"`
	MinVersion     string        `yaml:"min_version" json:"min_version"`
	ReloadInterval time.Duration `yaml:"reload_interval" json:"reload_interval"`
}

// Server TLS defaults and limits.
const (
	DefaultTLSPort           = 8443
	DefaultTLSMinVersion     = "1.2"
	DefaultTLSReloadInterval = 30 * time.Second
	MaxTLSReloadInterval     = time.Minute
)

// HTTPOn reports whether the plain HTTP listener is on.
func (s ServerConfig) HTTPOn() bool { return s.HTTPEnabled == nil || *s.HTTPEnabled }

// ServingAddr is the address the gateway answers on: the HTTP listener, or
// the HTTPS one when HTTP is off.
func (c *Config) ServingAddr() string {
	if c.Server.HTTPOn() {
		return c.Addr()
	}
	return c.TLSAddr()
}

// TLSAddr returns the HTTPS listen address.
func (c *Config) TLSAddr() string {
	return net.JoinHostPort(c.Server.Host, strconv.Itoa(c.Server.TLS.Port))
}

func (s *ServerConfig) envListenerSwitch(name string, dst *bool) {
	v := os.Getenv(name)
	if v == "" {
		return
	}
	b, err := strconv.ParseBool(strings.TrimSpace(v))
	if err != nil {
		s.envErrors = append(s.envErrors, fmt.Sprintf("%s must be true or false, got %q", name, v))
		return
	}
	*dst = b
}

func applyListenerAndSecurityHeaderEnv(cfg *Config) {
	if os.Getenv("AGENTCC_HTTP_ENABLED") != "" {
		httpOn := cfg.Server.HTTPOn()
		cfg.Server.envListenerSwitch("AGENTCC_HTTP_ENABLED", &httpOn)
		cfg.Server.HTTPEnabled = &httpOn
	}
	cfg.Server.envListenerSwitch("AGENTCC_TLS_ENABLED", &cfg.Server.TLS.Enabled)
	envInt("AGENTCC_TLS_PORT", &cfg.Server.TLS.Port)
	if v := os.Getenv("AGENTCC_TLS_CERT_FILE"); v != "" {
		cfg.Server.TLS.CertFile = v
	}
	if v := os.Getenv("AGENTCC_TLS_KEY_FILE"); v != "" {
		cfg.Server.TLS.KeyFile = v
	}
	if v := os.Getenv("AGENTCC_TLS_MIN_VERSION"); v != "" {
		cfg.Server.TLS.MinVersion = v
	}
	envDuration("AGENTCC_TLS_RELOAD_INTERVAL", &cfg.Server.TLS.ReloadInterval)

	if os.Getenv("AGENTCC_SECURITY_HEADERS_ENABLED") != "" {
		headersOn := cfg.Server.SecurityHeaders.On()
		cfg.Server.envListenerSwitch("AGENTCC_SECURITY_HEADERS_ENABLED", &headersOn)
		cfg.Server.SecurityHeaders.Enabled = &headersOn
	}
	envDuration("AGENTCC_HSTS_MAX_AGE", &cfg.Server.SecurityHeaders.HSTSMaxAge)
	cfg.Server.envListenerSwitch("AGENTCC_HSTS_INCLUDE_SUBDOMAINS", &cfg.Server.SecurityHeaders.HSTSIncludeSubdomains)
}

func (s ServerConfig) validateListeners() error {
	if len(s.envErrors) > 0 {
		return fmt.Errorf("%s", strings.Join(s.envErrors, "; "))
	}
	t := s.TLS
	if !s.HTTPOn() && !t.Enabled {
		return fmt.Errorf("server.http_enabled is false and server.tls.enabled is false: turn on at least one listener")
	}
	if !t.Enabled {
		return nil
	}
	if t.CertFile == "" || t.KeyFile == "" {
		return fmt.Errorf("server.tls.enabled needs server.tls.cert_file and server.tls.key_file (AGENTCC_TLS_CERT_FILE, AGENTCC_TLS_KEY_FILE)")
	}
	if t.Port < 1 || t.Port > 65535 {
		return fmt.Errorf("server.tls.port must be between 1 and 65535, got %d", t.Port)
	}
	if s.HTTPOn() && t.Port == s.Port {
		return fmt.Errorf("server.tls.port %d is also server.port: the HTTP and HTTPS listeners need their own ports", t.Port)
	}
	if _, err := ParseTLSMinVersion(t.MinVersion); err != nil {
		return err
	}
	if t.ReloadInterval <= 0 || t.ReloadInterval > MaxTLSReloadInterval {
		return fmt.Errorf("server.tls.reload_interval must be above 0 and at most %s, got %s", MaxTLSReloadInterval, t.ReloadInterval)
	}
	return nil
}

func (s SecurityHeadersConfig) validate() error {
	if s.HSTSMaxAge < 0 {
		return fmt.Errorf("server.security_headers.hsts_max_age must be 0 or more, got %s", s.HSTSMaxAge)
	}
	if s.HSTSPreload && (!s.HSTSIncludeSubdomains || s.HSTSMaxAge < MinHSTSPreloadMaxAge) {
		return fmt.Errorf("server.security_headers.hsts_preload needs hsts_include_subdomains and an hsts_max_age of at least %s", MinHSTSPreloadMaxAge)
	}
	return nil
}

// ParseTLSMinVersion returns the crypto/tls version for server.tls.min_version.
func ParseTLSMinVersion(v string) (uint16, error) {
	switch strings.TrimSpace(v) {
	case "", "1.2":
		return tls.VersionTLS12, nil
	case "1.3":
		return tls.VersionTLS13, nil
	}
	return 0, fmt.Errorf("server.tls.min_version must be \"1.2\" or \"1.3\", got %q", v)
}

// ProviderCredentials lists the credential values of every configured provider.
func (c *Config) ProviderCredentials() []string {
	if c == nil {
		return nil
	}
	var out []string
	for _, p := range c.Providers {
		for _, s := range []string{p.APIKey, p.AWSSecretAccessKey, p.AWSSessionToken, ServiceAccountPrivateKey(p.ServiceAccountJSON)} {
			if s != "" {
				out = append(out, s)
			}
		}
		for name, value := range p.Headers {
			value = strings.TrimSpace(value)
			if value == "" || !credentialHeaderName(name) {
				continue
			}
			out = append(out, value)
			if token := schemeToken(value); token != "" {
				out = append(out, token)
			}
		}
	}
	return out
}

// ServiceAccountPrivateKey is the private_key of a Google service account JSON.
func ServiceAccountPrivateKey(serviceAccountJSON string) string {
	if strings.TrimSpace(serviceAccountJSON) == "" {
		return ""
	}
	var account struct {
		PrivateKey string `json:"private_key"`
	}
	if err := json.Unmarshal([]byte(serviceAccountJSON), &account); err != nil {
		return ""
	}
	return account.PrivateKey
}

// VideoCredentials lists the credentials the video service calls out with.
func (c *Config) VideoCredentials() []string {
	if c == nil {
		return nil
	}
	var out []string
	for _, p := range c.Video.Providers {
		if p.APIKey != "" {
			out = append(out, p.APIKey)
		}
	}
	if s := c.Video.Artifacts.S3.SecretKey; s != "" {
		out = append(out, s)
	}
	return out
}

// AgentCredentials lists the credentials sent to configured A2A agents and MCP servers.
func (c *Config) AgentCredentials() []string {
	if c == nil {
		return nil
	}
	var out []string
	for _, a := range c.A2A.Agents {
		for _, s := range []string{a.Auth.Token, a.Auth.Key} {
			if s != "" {
				out = append(out, s)
			}
		}
	}
	for _, m := range c.MCP.Servers {
		for _, s := range []string{m.Auth.Token, m.Auth.Key} {
			if s != "" {
				out = append(out, s)
			}
		}
	}
	return out
}

var credentialSchemes = []string{"bearer", "basic", "token", "apikey", "digest", "key"}

var nonCredentialHeaderSuffixes = []string{
	"-id", "-type", "-scheme", "-version", "-scope", "-scopes", "-limit", "-budget",
}

var nonCredentialHeaderNames = []string{"idempotency-key", "x-portkey-provider"}

func schemeToken(value string) string {
	scheme, token, ok := strings.Cut(value, " ")
	if !ok {
		return ""
	}
	for _, known := range credentialSchemes {
		if strings.EqualFold(scheme, known) {
			return strings.TrimSpace(token)
		}
	}
	return ""
}

func credentialHeaderName(name string) bool {
	lower := strings.ToLower(strings.TrimSpace(name))
	for _, known := range nonCredentialHeaderNames {
		if lower == known {
			return false
		}
	}
	for _, suffix := range nonCredentialHeaderSuffixes {
		if strings.HasSuffix(lower, suffix) {
			return false
		}
	}
	for _, needle := range []string{"auth", "key", "token", "secret", "password", "credential", "signature", "cookie"} {
		if strings.Contains(lower, needle) {
			return true
		}
	}
	return false
}

// bareZeroHSTSMaxAge reads server.security_headers.hsts_max_age: 0 as "0s".
func bareZeroHSTSMaxAge(doc *yaml.Node) error {
	if doc.Kind != yaml.DocumentNode || len(doc.Content) == 0 {
		return nil
	}
	n := doc.Content[0]
	for _, key := range []string{"server", "security_headers", "hsts_max_age"} {
		n = mappingValue(n, key)
		if n == nil {
			return nil
		}
	}
	if n.Kind != yaml.ScalarNode || n.ShortTag() != "!!int" {
		return nil
	}
	var v int64
	if err := n.Decode(&v); err != nil || v != 0 {
		return fmt.Errorf("line %d: server.security_headers.hsts_max_age %s is a bare number; use a duration like 31536000s or 8760h, or 0s to send no Strict-Transport-Security", n.Line, n.Value)
	}
	n.Value, n.Tag = "0s", "!!str"
	return nil
}

func mappingValue(n *yaml.Node, key string) *yaml.Node {
	if n == nil || n.Kind != yaml.MappingNode {
		return nil
	}
	for i := 0; i+1 < len(n.Content); i += 2 {
		if n.Content[i].Value == key {
			return n.Content[i+1]
		}
	}
	return nil
}
