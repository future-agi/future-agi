package config

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestSecurityHeadersDefaults(t *testing.T) {
	fromDefault := DefaultConfig()
	fromLoad, err := Load("")
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	for name, cfg := range map[string]*Config{"DefaultConfig": fromDefault, "Load": fromLoad} {
		s := cfg.Server.SecurityHeaders
		if !s.On() || s.Enabled != nil {
			t.Errorf("%s: security headers enabled=%v, want unset (nil means on)", name, s.Enabled)
		}
		if s.HSTSMaxAge != 365*24*time.Hour || s.HSTSIncludeSubdomains || s.HSTSPreload {
			t.Errorf("%s: security headers = %+v, want a one-year max-age, no includeSubDomains, no preload", name, s)
		}
	}
	if err := fromDefault.Validate(); err != nil {
		t.Errorf("default config does not validate: %v", err)
	}
}

func TestSecurityHeadersFromEnv(t *testing.T) {
	t.Setenv("AGENTCC_SECURITY_HEADERS_ENABLED", "false")
	t.Setenv("AGENTCC_HSTS_MAX_AGE", "4320h")
	t.Setenv("AGENTCC_HSTS_INCLUDE_SUBDOMAINS", "true")

	cfg, err := Load("")
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	s := cfg.Server.SecurityHeaders
	if s.On() {
		t.Error("AGENTCC_SECURITY_HEADERS_ENABLED=false left the headers on")
	}
	if s.HSTSMaxAge != 4320*time.Hour || !s.HSTSIncludeSubdomains {
		t.Errorf("security headers = %+v, want a 4320h max-age with includeSubDomains", s)
	}
}

// security_headers from the file, and the env turning them back on.
func TestSecurityHeadersFromFileAndEnv(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.yaml")
	body := "server:\n  security_headers:\n    enabled: false\n    hsts_max_age: 720h\n"
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, err := Load(path)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.Server.SecurityHeaders.On() || cfg.Server.SecurityHeaders.HSTSMaxAge != 720*time.Hour {
		t.Errorf("security headers from the file = %+v, want off with a 720h max-age", cfg.Server.SecurityHeaders)
	}

	t.Setenv("AGENTCC_SECURITY_HEADERS_ENABLED", "true")
	cfg, err = Load(path)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if !cfg.Server.SecurityHeaders.On() {
		t.Error("AGENTCC_SECURITY_HEADERS_ENABLED=true did not override the file")
	}

	// A zero max-age in the file turns Strict-Transport-Security off, as a
	// bare 0, a quoted "0" or 0s, rather than stopping startup.
	for _, value := range []string{"0", `"0"`, "0s"} {
		t.Run("hsts_max_age="+value, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "config.yaml")
			body := "server:\n  security_headers:\n    hsts_max_age: " + value + "\n"
			if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
				t.Fatal(err)
			}
			cfg, err := Load(path)
			if err != nil {
				t.Fatalf("Load: %v", err)
			}
			if got := cfg.Server.SecurityHeaders.HSTSMaxAge; got != 0 {
				t.Errorf("hsts_max_age = %s, want 0", got)
			}
		})
	}

	// Any other bare number is refused with the fix, not read as seconds.
	t.Run("hsts_max_age=3600", func(t *testing.T) {
		path := filepath.Join(t.TempDir(), "config.yaml")
		body := "server:\n  security_headers:\n    hsts_max_age: 3600\n"
		if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
		_, err := Load(path)
		want := "hsts_max_age 3600 is a bare number; use a duration like 31536000s or 8760h"
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Fatalf("Load = %v, want an error containing %q", err, want)
		}
	})
}

// A switch that is not true or false fails startup rather than being ignored.
func TestSecurityHeadersSwitchFromEnvRefusesGarbage(t *testing.T) {
	for _, tt := range []struct{ name, value string }{
		{"AGENTCC_SECURITY_HEADERS_ENABLED", "off"},
		{"AGENTCC_SECURITY_HEADERS_ENABLED", "yes"},
		{"AGENTCC_HSTS_INCLUDE_SUBDOMAINS", "on"},
	} {
		t.Run(tt.name+"="+tt.value, func(t *testing.T) {
			t.Setenv(tt.name, tt.value)
			_, err := Load("")
			if err == nil || !strings.Contains(err.Error(), tt.name+" must be true or false") {
				t.Fatalf("Load = %v, want a refusal naming %s", err, tt.name)
			}
		})
	}
}

func TestSecurityHeadersValidate(t *testing.T) {
	tests := []struct {
		name   string
		modify func(*SecurityHeadersConfig)
		want   string // empty: valid
	}{
		{"no HSTS", func(s *SecurityHeadersConfig) { s.HSTSMaxAge = 0 }, ""},
		{"include subdomains", func(s *SecurityHeadersConfig) { s.HSTSIncludeSubdomains = true }, ""},
		{"preload", func(s *SecurityHeadersConfig) { s.HSTSIncludeSubdomains = true; s.HSTSPreload = true }, ""},
		{"negative max-age", func(s *SecurityHeadersConfig) { s.HSTSMaxAge = -time.Second }, "hsts_max_age must be 0 or more"},
		{"preload without include subdomains", func(s *SecurityHeadersConfig) { s.HSTSPreload = true }, "hsts_preload needs hsts_include_subdomains"},
		{"preload under a year", func(s *SecurityHeadersConfig) {
			s.HSTSIncludeSubdomains = true
			s.HSTSPreload = true
			s.HSTSMaxAge = 180 * 24 * time.Hour
		}, "hsts_preload needs hsts_include_subdomains"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			cfg := DefaultConfig()
			tt.modify(&cfg.Server.SecurityHeaders)
			err := cfg.Validate()
			if tt.want == "" {
				if err != nil {
					t.Fatalf("Validate: %v, want valid", err)
				}
				return
			}
			if err == nil || !strings.Contains(err.Error(), tt.want) {
				t.Fatalf("Validate = %v, want an error containing %q", err, tt.want)
			}
		})
	}
}
