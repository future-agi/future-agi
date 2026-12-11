package main

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// A config key's guardrail policy is registered under the key's cfg_N id, the
// id requests carry as auth_key_id, and never under the legacy key_N.
func TestRegisterConfigKeyPolicies_UsesCfgIDs(t *testing.T) {
	keys := []config.AuthKeyConfig{
		{Name: "plain", Key: "sk-agentcc-plain"},
		{Name: "with-policy", Key: "sk-agentcc-with-policy", Guardrails: &config.KeyGuardrailPolicyConfig{
			Overrides: []config.KeyGuardrailOverride{{Name: "pii-detection", Action: "log"}},
		}},
	}
	keyStore := auth.NewKeyStore(config.AuthConfig{Enabled: true, Keys: keys})
	store := policy.NewStore()

	registerConfigKeyPolicies(store, keyStore, keys)

	p := store.Get("cfg_2")
	if p == nil || p.Overrides["pii-detection"].Action != "log" {
		t.Fatalf("policy for cfg_2 = %+v, want the configured override", p)
	}
	for _, id := range []string{"cfg_1", "key_1", "key_2"} {
		if store.Get(id) != nil {
			t.Errorf("a policy was registered under %s", id)
		}
	}
}

// When the credit store cannot be asked, the legacy balance counts as held, so
// the synced key it guards stays refused.
func TestLegacyConfigBalanceCheck_FailsClosed(t *testing.T) {
	held := legacyConfigBalanceCheck(redisstate.NewCreditStore(nil, "test:credits:"))
	if !held("key_1") {
		t.Error("an unreachable credit store reported no legacy balance")
	}
}
