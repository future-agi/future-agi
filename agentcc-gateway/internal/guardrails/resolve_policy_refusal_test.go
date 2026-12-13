package guardrails

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

type noopPreGuardrail struct{}

func (noopPreGuardrail) Name() string { return "noop-pre" }
func (noopPreGuardrail) Stage() Stage { return StagePre }
func (noopPreGuardrail) Check(context.Context, *CheckInput) *CheckResult {
	return &CheckResult{}
}

func TestGuardrailPlugin_ResolvePolicyRefusalSetsGuardrailRefused(t *testing.T) {
	eng := NewEngine(config.GuardrailsConfig{
		Rules: []config.GuardrailRuleConfig{
			{Name: "noop-pre", Stage: "pre", Action: "block"},
		},
	}, map[string]Guardrail{
		"noop-pre": noopPreGuardrail{},
	})
	plugin := NewPlugin(eng, nil, nil, nil, nil)

	tests := []struct {
		name     string
		metadata map[string]string
	}{
		{
			name: "disallowed override",
			metadata: map[string]string{
				"x-guardrail-policy": "disabled",
			},
		},
		{
			name: "invalid policy value",
			metadata: map[string]string{
				"x-guardrail-policy":        "unknown-mode",
				"key_allow_policy_override": "true",
			},
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			rc := &models.RequestContext{
				RequestID: "req-policy-refusal",
				Metadata:  tc.metadata,
			}
			res := plugin.ProcessRequest(context.Background(), rc)
			if res.Action != pipeline.ShortCircuit || res.Error == nil {
				t.Fatalf("ProcessRequest action=%v err=%v, want ShortCircuit with error", res.Action, res.Error)
			}
			if !rc.Flags.GuardrailRefused {
				t.Fatal("expected rc.Flags.GuardrailRefused=true on resolvePolicy refusal")
			}
			// No guardrail ran, so logs, audit and analytics must not count a trigger.
			if rc.Flags.GuardrailTriggered {
				t.Fatal("expected rc.Flags.GuardrailTriggered=false on resolvePolicy refusal")
			}
		})
	}
}
