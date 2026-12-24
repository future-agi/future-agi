package tenant

import "testing"

func TestRateLimitConfigResolutionAndPrecedence(t *testing.T) {
	t.Run("nil or disabled config returns zero buckets", func(t *testing.T) {
		var nilCfg *RateLimitConfig
		if nilCfg.HasAnyLimits() {
			t.Fatal("nil config should report HasAnyLimits=false")
		}
		if got := nilCfg.EffectiveDefaultOutputTokens(); got != 0 {
			t.Fatalf("nil default output tokens = %d, want 0 (no output reserved)", got)
		}

		off := &RateLimitConfig{
			Enabled:   false,
			GlobalRPM: 100,
			Keys:      map[string]*RateLimitBucket{"k1": {RPM: 10}},
		}
		if off.HasAnyLimits() || !off.EffectiveOrgBucket().IsZero() || !off.ResolveBucket(RateLimitScopeKey, "k1").IsZero() {
			t.Fatal("disabled config must return zero buckets")
		}
	})

	t.Run("legacy flat fields and defaults merge with per-entity overrides", func(t *testing.T) {
		cfg := &RateLimitConfig{
			Enabled:             true,
			GlobalRPM:           1000,
			GlobalTPM:           -5, // negative clamped to 0
			GlobalRPS:           25,
			GlobalMaxConcurrent: 30,
			PerKeyRPM:           100,
			PerKeyTPM:           50000,
			PerKeyMaxParallel:   4,
			PerModelRPM:         200,
			PerUserRPM:          40,
			Defaults: &RateLimitDefaults{
				Team:     &RateLimitBucket{RPM: 500, TPM: 120000, RPS: 15, MaxConcurrent: 10},
				Key:      &RateLimitBucket{RPS: 8},
				Model:    &RateLimitBucket{TPM: 80000, MaxConcurrent: 6},
				Provider: &RateLimitBucket{RPM: 600, MaxConcurrent: 20},
			},
			Teams: map[string]*RateLimitBucket{
				"eng": {RPM: 750, MaxConcurrent: 16},
			},
			Keys: map[string]*RateLimitBucket{
				"prod-key": {RPM: 250, TPM: 90000},
			},
			Models: map[string]*RateLimitBucket{
				"gpt-5": {RPM: 50},
			},
			Providers: map[string]*RateLimitBucket{
				"openai": {RPS: 12, MaxConcurrent: 10},
			},
		}

		if !cfg.HasAnyLimits() {
			t.Fatal("expected HasAnyLimits=true")
		}
		if got := cfg.EffectiveOrgBucket(); got != (RateLimitBucket{RPM: 1000, TPM: 0, RPS: 25, MaxConcurrent: 30}) {
			t.Fatalf("org bucket = %+v", got)
		}
		// Unmatched key inherits legacy per_key_* + defaults.key.rps.
		if got := cfg.ResolveBucket(RateLimitScopeKey, "unknown"); got != (RateLimitBucket{RPM: 100, TPM: 50000, RPS: 8, MaxConcurrent: 4}) {
			t.Fatalf("default key bucket = %+v", got)
		}
		// Multi-identifier key lookup matches by key name when gateway_key_id is absent.
		if got := cfg.ResolveBucket(RateLimitScopeKey, "gk_123", "prod-key", "sk-abc"); got != (RateLimitBucket{RPM: 250, TPM: 90000, RPS: 8, MaxConcurrent: 4}) {
			t.Fatalf("prod-key bucket = %+v", got)
		}
		if got := cfg.ResolveBucket(RateLimitScopeTeam, "eng"); got != (RateLimitBucket{RPM: 750, TPM: 120000, RPS: 15, MaxConcurrent: 16}) {
			t.Fatalf("eng team bucket = %+v", got)
		}
		if got := cfg.ResolveBucket(RateLimitScopeUser, "u1"); got != (RateLimitBucket{RPM: 40}) {
			t.Fatalf("user bucket = %+v", got)
		}
		if got := cfg.ResolveBucket(RateLimitScopeModel, "gpt-5"); got != (RateLimitBucket{RPM: 50, TPM: 80000, MaxConcurrent: 6}) {
			t.Fatalf("gpt-5 bucket = %+v", got)
		}
		if got := cfg.ResolveBucket(RateLimitScopeProvider, "openai"); got != (RateLimitBucket{RPM: 600, RPS: 12, MaxConcurrent: 10}) {
			t.Fatalf("openai provider bucket = %+v", got)
		}
	})

	t.Run("default_output_tokens override", func(t *testing.T) {
		cfg := &RateLimitConfig{Enabled: true, DefaultOutputTokens: 1500}
		if got := cfg.EffectiveDefaultOutputTokens(); got != 1500 {
			t.Fatalf("EffectiveDefaultOutputTokens = %d, want 1500", got)
		}
	})

	// A config saved before default_output_tokens existed (or with it 0)
	// reserves no output tokens, as token limits did before the field.
	t.Run("default_output_tokens unset reserves no output", func(t *testing.T) {
		for _, cfg := range []*RateLimitConfig{
			{Enabled: true, GlobalTPM: 1000},
			{Enabled: true, GlobalTPM: 1000, DefaultOutputTokens: 0},
			{Enabled: true, PerKeyTPM: 1000, DefaultOutputTokens: -1},
		} {
			if got := cfg.EffectiveDefaultOutputTokens(); got != 0 {
				t.Fatalf("EffectiveDefaultOutputTokens(%+v) = %d, want 0", cfg, got)
			}
		}
	})
}
