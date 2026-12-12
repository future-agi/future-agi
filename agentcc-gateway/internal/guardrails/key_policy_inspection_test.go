package guardrails_test

import (
	"context"
	"encoding/json"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestKeyPolicyInspectionContractAndPassThrough(t *testing.T) {
	piiGuard := pii.New(nil)
	makePlugin := func(mode string) *guardrails.GuardrailPlugin {
		store := tenant.NewStore()
		store.Set("org-kp", &tenant.OrgConfig{
			Guardrails: &tenant.GuardrailConfig{
				KeyPolicies: []*tenant.KeyGuardrailPolicy{{
					ID:     "pol-pii",
					Name:   "qa-keypolicy-pii",
					Mode:   mode,
					KeyIDs: []string{"key-kp"},
					Checks: map[string]*tenant.GuardrailCheck{
						"pii-detection": {Enabled: true, Action: "block", ConfidenceThreshold: 0.8},
					},
				}},
			},
		})
		return guardrails.NewPlugin(nil, map[string]guardrails.Guardrail{"pii-detection": piiGuard}, nil, nil, store)
	}

	t.Run("enforce passes clean text and blocks SSN when contract is complete", func(t *testing.T) {
		p := makePlugin("enforce")

		clean := models.AcquireRequestContext()
		defer clean.Release()
		clean.Metadata["org_id"] = "org-kp"
		clean.Metadata["auth_key_id"] = "key-kp"
		clean.Request = &models.ChatCompletionRequest{
			Model:    "gpt-4o-mini",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"Reply only: OK"`)}},
		}
		clean.Inspection = models.NewInspectionState(models.InspectionContract{
			Operation: "chat.completions",
			Input:     models.InspectionSupported,
			Output:    models.InspectionSupported,
		})
		clean.Inspection.BindPrincipal("org-kp", "key-kp")
		clean.Inspection.Complete(models.InspectionInput, clean.Request)

		if res := p.ProcessRequest(context.Background(), clean); res.Error != nil {
			t.Fatalf("clean prompt refused: %+v", res.Error)
		}

		dirty := models.AcquireRequestContext()
		defer dirty.Release()
		dirty.Metadata["org_id"] = "org-kp"
		dirty.Metadata["auth_key_id"] = "key-kp"
		dirty.Request = &models.ChatCompletionRequest{
			Model:    "gpt-4o-mini",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"My SSN is 078-05-1120"`)}},
		}
		dirty.Inspection = models.NewInspectionState(models.InspectionContract{
			Operation: "chat.completions",
			Input:     models.InspectionSupported,
			Output:    models.InspectionSupported,
		})
		dirty.Inspection.BindPrincipal("org-kp", "key-kp")
		dirty.Inspection.Complete(models.InspectionInput, dirty.Request)

		res := p.ProcessRequest(context.Background(), dirty)
		if res.Error == nil || res.Error.Status != http.StatusForbidden || res.Error.Code != "content_blocked" {
			t.Fatalf("SSN prompt result = %+v, want 403 content_blocked", res)
		}
	})

	t.Run("monitor records only real matches", func(t *testing.T) {
		p := makePlugin("monitor")

		clean := models.AcquireRequestContext()
		defer clean.Release()
		clean.Metadata["org_id"] = "org-kp"
		clean.Metadata["auth_key_id"] = "key-kp"
		clean.Request = &models.ChatCompletionRequest{
			Model:    "gpt-4o-mini",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"Reply only: OK"`)}},
		}
		clean.Inspection = models.NewInspectionState(models.InspectionContract{
			Operation: "chat.completions",
			Input:     models.InspectionSupported,
			Output:    models.InspectionSupported,
		})
		clean.Inspection.BindPrincipal("org-kp", "key-kp")
		clean.Inspection.Complete(models.InspectionInput, clean.Request)

		if res := p.ProcessRequest(context.Background(), clean); res.Error != nil || res.Action != pipeline.Continue {
			t.Fatalf("monitor clean prompt refused: %+v", res)
		}
		if len(clean.GuardrailResults) != 0 || clean.Flags.GuardrailMonitored {
			t.Fatalf("monitor clean prompt recorded false match: monitored=%v results=%+v", clean.Flags.GuardrailMonitored, clean.GuardrailResults)
		}

		dirty := models.AcquireRequestContext()
		defer dirty.Release()
		dirty.Metadata["org_id"] = "org-kp"
		dirty.Metadata["auth_key_id"] = "key-kp"
		dirty.Request = &models.ChatCompletionRequest{
			Model:    "gpt-4o-mini",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"My SSN is 078-05-1120"`)}},
		}
		dirty.Inspection = models.NewInspectionState(models.InspectionContract{
			Operation: "chat.completions",
			Input:     models.InspectionSupported,
			Output:    models.InspectionSupported,
		})
		dirty.Inspection.BindPrincipal("org-kp", "key-kp")
		dirty.Inspection.Complete(models.InspectionInput, dirty.Request)

		if res := p.ProcessRequest(context.Background(), dirty); res.Error != nil || res.Action != pipeline.Continue {
			t.Fatalf("monitor SSN prompt refused: %+v", res)
		}
		if !dirty.Flags.GuardrailMonitored || len(dirty.GuardrailResults) != 1 || dirty.GuardrailResults[0].Name != "pii-detection" || dirty.GuardrailResults[0].Outcome != "would_block" {
			t.Fatalf("monitor SSN prompt results = %+v (monitored=%v), want 1 pii-detection would_block", dirty.GuardrailResults, dirty.Flags.GuardrailMonitored)
		}
	})

	t.Run("pass-through body completes selected input lazily", func(t *testing.T) {
		p := makePlugin("enforce")

		clean := models.AcquireRequestContext()
		defer clean.Release()
		clean.Metadata["org_id"] = "org-kp"
		clean.Metadata["auth_key_id"] = "key-kp"
		clean.PassThrough = requestview.Anthropic([]byte(`{"model":"claude","max_tokens":16,"messages":[{"role":"user","content":"Reply only: OK"}]}`))
		clean.Inspection = models.NewInspectionState(models.InspectionContract{
			Operation: "anthropic.messages",
			Input:     models.InspectionSupported,
			Output:    models.InspectionSupported,
		})
		clean.Inspection.BindPrincipal("org-kp", "key-kp")
		if res := p.ProcessRequest(context.Background(), clean); res.Error != nil {
			t.Fatalf("pass-through clean prompt refused: %+v", res.Error)
		}

		dirty := models.AcquireRequestContext()
		defer dirty.Release()
		dirty.Metadata["org_id"] = "org-kp"
		dirty.Metadata["auth_key_id"] = "key-kp"
		dirty.PassThrough = requestview.Anthropic([]byte(`{"model":"claude","max_tokens":16,"messages":[{"role":"user","content":"My SSN is 078-05-1120"}]}`))
		dirty.Inspection = models.NewInspectionState(models.InspectionContract{
			Operation: "anthropic.messages",
			Input:     models.InspectionSupported,
			Output:    models.InspectionSupported,
		})
		dirty.Inspection.BindPrincipal("org-kp", "key-kp")
		res := p.ProcessRequest(context.Background(), dirty)
		if res.Error == nil || res.Error.Status != http.StatusForbidden || res.Error.Code != "content_blocked" {
			t.Fatalf("pass-through SSN prompt result = %+v, want 403 content_blocked", res)
		}
	})
}
