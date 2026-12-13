package server

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestProviderRejectsMultipleChoices(t *testing.T) {
	if !providerRejectsMultipleChoices("openrouter") {
		t.Fatal("openrouter must reject n > 1")
	}
	if providerRejectsMultipleChoices("openai") {
		t.Fatal("openai must allow n > 1")
	}
}

func TestOperatorGuardrailChecksOmitsSecrets(t *testing.T) {
	checks := operatorGuardrailChecks(&config.Config{
		Guardrails: config.GuardrailsConfig{
			Enabled: true,
			Rules: []config.GuardrailRuleConfig{
				{Name: "pii-detection", Stage: "pre", Action: "block", Config: map[string]interface{}{"api_key": "top-secret"}},
			},
		},
	})
	if len(checks) != 1 || checks[0]["name"] != "pii-detection" || checks[0]["action"] != "block" {
		t.Fatalf("unexpected checks: %+v", checks)
	}
	if _, leaked := checks[0]["config"]; leaked {
		t.Fatal("operatorGuardrailChecks must not include rule config or secrets")
	}
}
