package guardrails

import (
	"context"
	"math"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestPostDiagnosticsSanitizedOnBlockAndWarn(t *testing.T) {
	const rawSecret = "upstream-vault-credential-9921-raw"
	rawMsg := "matched output secret=" + rawSecret + "\r\n" + strings.Repeat("A", 1024)

	t.Run("static post block", func(t *testing.T) {
		registry := map[string]Guardrail{
			"output-check": &mockGuardrail{
				name:   "output-check",
				stage:  StagePost,
				result: &CheckResult{Pass: false, Score: 0.95, Message: rawMsg},
			},
		}
		eng := NewEngine(config.GuardrailsConfig{
			Rules: []config.GuardrailRuleConfig{
				{Name: "output-check", Stage: "post", Mode: "sync", Action: "block", Threshold: 0.5},
			},
		}, registry)
		plugin := NewPlugin(eng, registry, nil, nil, nil)

		rc := orgPostContext()
		defer rc.Release()
		rc.AddLogSecrets(rawSecret)

		res := plugin.ProcessResponse(context.Background(), rc)
		if res.Error == nil {
			t.Fatal("expected static post block error")
		}
		if strings.Contains(res.Error.Message, rawSecret) {
			t.Fatalf("block error leaked registered secret: %q", res.Error.Message)
		}
		if strings.ContainsAny(res.Error.Message, "\r\n") {
			t.Fatalf("block error kept control chars: %q", res.Error.Message)
		}
		if len(rc.GuardrailResults) != 1 {
			t.Fatalf("GuardrailResults = %+v, want 1 entry", rc.GuardrailResults)
		}
		stored := rc.GuardrailResults[0].Message
		if strings.Contains(stored, rawSecret) {
			t.Fatalf("stored GuardrailResult leaked secret: %q", stored)
		}
		if len(stored) > maxGuardrailDiagnosticBytes {
			t.Fatalf("stored GuardrailResult length = %d, want <= %d", len(stored), maxGuardrailDiagnosticBytes)
		}
	})

	t.Run("org post warn", func(t *testing.T) {
		registry := map[string]Guardrail{
			"output-check": &mockGuardrail{
				name:   "output-check",
				stage:  StagePost,
				result: &CheckResult{Pass: false, Score: 0.95, Message: rawMsg},
			},
		}
		tenants := tenant.NewStore()
		tenants.Set("org-post", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{
			Checks: map[string]*tenant.GuardrailCheck{
				"output-check": {Enabled: true, Action: "warn", ConfidenceThreshold: 0.5},
			},
		}})
		plugin := NewPlugin(nil, registry, nil, nil, tenants)

		rc := orgPostContext()
		defer rc.Release()
		rc.AddLogSecrets(rawSecret)

		res := plugin.ProcessResponse(context.Background(), rc)
		if res.Error != nil {
			t.Fatalf("warn check returned unexpected error: %v", res.Error)
		}
		warn := rc.Metadata["guardrail_warnings"]
		if strings.Contains(warn, rawSecret) {
			t.Fatalf("guardrail_warnings leaked secret: %q", warn)
		}
		if len(warn) > maxGuardrailDiagnosticBytes {
			t.Fatalf("guardrail_warnings length = %d, want <= %d", len(warn), maxGuardrailDiagnosticBytes)
		}
	})
}

func TestOrgSnapshot_RejectsOutOfRangeConfidenceThreshold(t *testing.T) {
	for _, bad := range []float64{-0.1, 1.5, math.NaN(), math.Inf(1)} {
		registry := map[string]Guardrail{
			"output-check": &mockGuardrail{
				name:   "output-check",
				stage:  StagePre,
				result: &CheckResult{Pass: true},
			},
		}
		tenants := tenant.NewStore()
		tenants.Set("org-bad-thresh", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{
			Checks: map[string]*tenant.GuardrailCheck{
				"output-check": {Enabled: true, Action: "block", ConfidenceThreshold: bad},
			},
		}})
		plugin := NewPlugin(nil, registry, nil, nil, tenants)

		if err := plugin.ReloadOrg("org-bad-thresh"); err == nil {
			t.Fatalf("ReloadOrg accepted invalid confidence_threshold=%v", bad)
		}
	}
}
