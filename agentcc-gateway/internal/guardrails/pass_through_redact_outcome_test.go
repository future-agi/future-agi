package guardrails

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// On a pass-through route backed by rc.PassThrough, a rewrite by either a
// gateway rule or an org check reaches the wire via ApplyChecks and is
// recorded as "redacted" without passThroughNote.
func TestPassThroughWireBackedRedactOutcome(t *testing.T) {
	t.Run("gateway_rule", func(t *testing.T) {
		g := &actionAwareRemediator{name: "pii", score: 0.9}
		registry := map[string]Guardrail{"pii": g}
		engine := NewEngine(config.GuardrailsConfig{
			Enabled:        true,
			DefaultTimeout: time.Second,
			Rules: []config.GuardrailRuleConfig{
				{Name: "pii", Stage: "pre", Mode: "sync", Action: "redact", Threshold: 0.5},
			},
		}, registry)
		p := NewPlugin(engine, registry, nil, nil, nil)

		pt := &passThrough{req: chatOf("contains SENSITIVE value")}
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.PassThrough = pt

		res := p.ProcessRequest(context.Background(), rc)
		if res.Action != pipeline.Continue {
			t.Fatalf("unexpected action: %+v", res)
		}
		if pt.applies != 1 {
			t.Fatalf("ApplyChecks calls = %d, want 1", pt.applies)
		}
		if len(rc.GuardrailResults) != 1 {
			t.Fatalf("got %d results, want 1: %+v", len(rc.GuardrailResults), rc.GuardrailResults)
		}
		got := rc.GuardrailResults[0]
		if got.Outcome != "redacted" || strings.Contains(got.Message, passThroughNote) {
			t.Fatalf("got outcome=%q message=%q, want redacted without passThroughNote", got.Outcome, got.Message)
		}
		if rc.Metadata["guardrail_action"] != "redacted" {
			t.Fatalf("guardrail_action = %q, want redacted", rc.Metadata["guardrail_action"])
		}
	})

	t.Run("org_check_action_redact", func(t *testing.T) {
		g := &actionAwareRemediator{name: "pii", score: 0.9}
		registry := map[string]Guardrail{"pii": g}
		tenants := tenant.NewStore()
		tenants.Set("org-pt", &tenant.OrgConfig{
			Guardrails: &tenant.GuardrailConfig{
				Checks: map[string]*tenant.GuardrailCheck{
					"pii": {Enabled: true, Action: "redact", ConfidenceThreshold: 0.5},
				},
			},
		})
		p := NewPlugin(nil, registry, nil, nil, tenants)

		pt := &passThrough{req: chatOf("contains SENSITIVE value")}
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.Metadata["org_id"] = "org-pt"
		rc.PassThrough = pt

		res := p.ProcessRequest(context.Background(), rc)
		if res.Action != pipeline.Continue {
			t.Fatalf("unexpected action: %+v", res)
		}
		if pt.applies != 1 {
			t.Fatalf("ApplyChecks calls = %d, want 1", pt.applies)
		}
		if len(rc.GuardrailResults) != 1 {
			t.Fatalf("got %d results, want 1: %+v", len(rc.GuardrailResults), rc.GuardrailResults)
		}
		got := rc.GuardrailResults[0]
		if got.Outcome != "redacted" || strings.Contains(got.Message, passThroughNote) {
			t.Fatalf("got outcome=%q message=%q, want redacted without passThroughNote", got.Outcome, got.Message)
		}
	})

	t.Run("org_check_remediator", func(t *testing.T) {
		registry := map[string]Guardrail{"pii": kpWireRewriter{}}
		tenants := tenant.NewStore()
		tenants.Set("org-pt", &tenant.OrgConfig{
			Guardrails: &tenant.GuardrailConfig{
				Checks: map[string]*tenant.GuardrailCheck{
					"pii": {Enabled: true, Action: "redact", ConfidenceThreshold: 0.5},
				},
			},
		})
		p := NewPlugin(nil, registry, nil, nil, tenants)

		pt := &passThrough{req: chatOf("my secret")}
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.Metadata["org_id"] = "org-pt"
		rc.PassThrough = pt

		res := p.ProcessRequest(context.Background(), rc)
		if res.Action != pipeline.Continue {
			t.Fatalf("unexpected action: %+v", res)
		}
		if pt.applies != 1 {
			t.Fatalf("ApplyChecks calls = %d, want 1", pt.applies)
		}
		if len(rc.GuardrailResults) != 1 {
			t.Fatalf("got %d results, want 1: %+v", len(rc.GuardrailResults), rc.GuardrailResults)
		}
		got := rc.GuardrailResults[0]
		if got.Outcome != "redacted" || strings.Contains(got.Message, passThroughNote) {
			t.Fatalf("got outcome=%q message=%q, want redacted without passThroughNote", got.Outcome, got.Message)
		}
	})

	t.Run("inspection_only_still_logged", func(t *testing.T) {
		g := &actionAwareRemediator{name: "pii", score: 0.9}
		registry := map[string]Guardrail{"pii": g}
		tenants := tenant.NewStore()
		tenants.Set("org-pt", &tenant.OrgConfig{
			Guardrails: &tenant.GuardrailConfig{
				Checks: map[string]*tenant.GuardrailCheck{
					"pii": {Enabled: true, Action: "redact", ConfidenceThreshold: 0.5},
				},
			},
		})
		p := NewPlugin(nil, registry, nil, nil, tenants)

		pt := &passThrough{req: chatOf("contains SENSITIVE value")}
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.Metadata["org_id"] = "org-pt"
		rc.PassThrough = pt
		rc.GuardrailInspectionOnly = true

		res := p.ProcessRequest(context.Background(), rc)
		if res.Action != pipeline.Continue {
			t.Fatalf("unexpected action: %+v", res)
		}
		if len(rc.GuardrailResults) != 1 {
			t.Fatalf("got %d results, want 1: %+v", len(rc.GuardrailResults), rc.GuardrailResults)
		}
		got := rc.GuardrailResults[0]
		if got.Outcome != "logged" || !strings.Contains(got.Message, passThroughNote) {
			t.Fatalf("got outcome=%q message=%q, want logged with passThroughNote", got.Outcome, got.Message)
		}
	})
}
