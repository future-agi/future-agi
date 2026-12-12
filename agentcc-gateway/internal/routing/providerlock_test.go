package routing

import (
	"testing"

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

func TestProviderLockOrgListIsRequestScoped(t *testing.T) {
	r := NewProviderLockResolver(config.ProviderLockConfig{
		Enabled:          true,
		AllowedProviders: []string{"a"},
		DenyProviders:    []string{"c"},
	})
	allowed := []string{"b", "c"}
	if err := r.ValidateForOrg("b", allowed); err != nil {
		t.Fatalf("organization target: %v", err)
	}
	if r.ValidateForOrg("a", allowed) == nil || r.ValidateForOrg("c", allowed) == nil {
		t.Fatal("expected organization list and explicit global denials to apply")
	}
	if r.Validate("a") != nil || r.Validate("b") == nil {
		t.Fatal("organization selection changed the global resolver")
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
