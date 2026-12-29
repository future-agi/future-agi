package routing

import (
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestNewProviderLockResolverRespectsEnabledFalse(t *testing.T) {
	cases := []struct {
		name string
		cfg  config.ProviderLockConfig
	}{
		{
			name: "explicit_disabled_empty_lists",
			cfg:  config.ProviderLockConfig{Enabled: false},
		},
		{
			name: "zero_value_config",
			cfg:  config.ProviderLockConfig{},
		},
		{
			name: "disabled_with_allow_list",
			cfg:  config.ProviderLockConfig{Enabled: false, AllowedProviders: []string{"openai"}},
		},
		{
			name: "disabled_with_deny_list",
			cfg:  config.ProviderLockConfig{Enabled: false, DenyProviders: []string{"anthropic"}},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			r := NewProviderLockResolver(tc.cfg)
			if r.IsEnabled() {
				t.Fatalf("NewProviderLockResolver(%+v).IsEnabled() = true, want false", tc.cfg)
			}
		})
	}
}

func TestProviderLockOrgListIsRequestScopedAndNarrowsGlobal(t *testing.T) {
	r := NewProviderLockResolver(config.ProviderLockConfig{
		Enabled:          true,
		AllowedProviders: []string{"a", "b"},
		DenyProviders:    []string{"c"},
	})
	// Org allowlist narrows global allowlist (b is in both; a is excluded by org; d cannot widen global).
	allowed := []string{"b", "c", "d"}
	if err := r.ValidateForOrg("b", allowed, nil); err != nil {
		t.Fatalf("organization narrowed target b: %v", err)
	}
	if r.ValidateForOrg("a", allowed, nil) == nil {
		t.Fatal("expected org allowlist to exclude a")
	}
	if r.ValidateForOrg("c", allowed, nil) == nil {
		t.Fatal("expected global deny list to block c")
	}
	if r.ValidateForOrg("d", allowed, nil) == nil {
		t.Fatal("expected org allowlist not to widen past global allowlist for d")
	}
	if r.Validate("a") != nil || r.Validate("d") == nil {
		t.Fatal("organization selection changed the global resolver")
	}

	// When global allowlist is unset (all allowed), org allowlist restricts to its subset.
	open := NewProviderLockResolver(config.ProviderLockConfig{Enabled: true})
	if err := open.ValidateForOrg("b", []string{"b"}, nil); err != nil {
		t.Fatalf("open global with org allowlist [b] rejected b: %v", err)
	}
	if open.ValidateForOrg("a", []string{"b"}, nil) == nil {
		t.Fatal("open global with org allowlist [b] allowed a")
	}
}

func TestNewProviderLockResolverEnabledTrue(t *testing.T) {
	r := NewProviderLockResolver(config.ProviderLockConfig{
		Enabled:          true,
		AllowedProviders: []string{"openai"},
		DenyProviders:    []string{"anthropic"},
	})
	if !r.IsEnabled() {
		t.Fatal("IsEnabled() = false, want true")
	}
	if err := r.Validate("openai"); err != nil {
		t.Fatalf("Validate(openai) unexpected error: %v", err)
	}
	if err := r.Validate("anthropic"); err == nil {
		t.Fatal("Validate(anthropic) = nil, want error for denied provider")
	}
	if err := r.Validate("gemini"); err == nil {
		t.Fatal("Validate(gemini) = nil, want error for unlisted provider")
	}
}

func TestProviderLockOrgDenyProvidersTakesPrecedence(t *testing.T) {
	r := NewProviderLockResolver(config.ProviderLockConfig{
		Enabled:          true,
		AllowedProviders: []string{"a", "b"},
	})
	if err := r.ValidateForOrg("a", []string{"a", "b"}, []string{"a"}); err == nil {
		t.Fatal("ValidateForOrg allowed a provider listed in org deny_providers")
	}
	if err := r.ValidateForOrg("b", []string{"a", "b"}, []string{"a"}); err != nil {
		t.Fatalf("ValidateForOrg rejected allowed non-denied provider: %v", err)
	}
}

func TestProviderLockExtractLockTrimsAndHonorsEmptyHeader(t *testing.T) {
	r := NewProviderLockResolver(config.ProviderLockConfig{Enabled: true})
	rc := &models.RequestContext{Metadata: map[string]string{"provider_lock": "  openai  "}}
	if got := r.ExtractLock(rc, http.Header{}); got != "openai" {
		t.Fatalf("ExtractLock(metadata) = %q, want openai", got)
	}
	hdr := http.Header{}
	hdr.Set("x-agentcc-provider-lock", "  anthropic  ")
	if got := r.ExtractLock(rc, hdr); got != "anthropic" {
		t.Fatalf("ExtractLock(padded header) = %q, want anthropic", got)
	}
	emptyHdr := http.Header{}
	emptyHdr.Set("x-agentcc-provider-lock", "")
	if got := r.ExtractLock(rc, emptyHdr); got != "" {
		t.Fatalf("ExtractLock(explicit empty header) = %q, want empty (no metadata fallback)", got)
	}
}
