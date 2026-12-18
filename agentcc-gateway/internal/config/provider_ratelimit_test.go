package config

import (
	"strings"
	"testing"
)

func TestProviderRateLimitValidation(t *testing.T) {
	base := func(rl *ProviderRateLimitConfig) *Config {
		cfg := DefaultConfig()
		cfg.Providers = map[string]ProviderConfig{
			"openai": {
				BaseURL:   "https://api.openai.com",
				APIFormat: "openai",
				RateLimit: rl,
			},
		}
		return cfg
	}

	if err := base(&ProviderRateLimitConfig{RPM: 600, TPM: 200000, RPS: 20, MaxConcurrent: 50}).Validate(); err != nil {
		t.Fatalf("valid provider rate_limit rejected: %v", err)
	}
	if err := base(&ProviderRateLimitConfig{}).Validate(); err != nil {
		t.Fatalf("zero provider rate_limit rejected: %v", err)
	}

	cases := []struct {
		name string
		rl   *ProviderRateLimitConfig
	}{
		{"negative rpm", &ProviderRateLimitConfig{RPM: -1}},
		{"negative tpm", &ProviderRateLimitConfig{TPM: -10}},
		{"negative rps", &ProviderRateLimitConfig{RPS: -1}},
		{"negative max_concurrent", &ProviderRateLimitConfig{MaxConcurrent: -2}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			err := base(tc.rl).Validate()
			if err == nil || !strings.Contains(err.Error(), "rate_limit") {
				t.Fatalf("Validate() = %v, want error naming rate_limit", err)
			}
		})
	}
}
