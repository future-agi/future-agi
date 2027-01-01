package guardrails_test

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/validation"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// One pattern that Go cannot compile stops the whole input validation of a policy on
// a key, also with a good pattern beside it: a harmless call is refused, unless
// guardrails fail open or the check does not block. The app says so in its note about
// such a policy (futureagi/agentcc/services/guardrail_mistakes.py).
func TestKeyPolicyRefusesCallsForAPatternThatCannotCompile(t *testing.T) {
	good, bad := []interface{}{"night"}, []interface{}{"night", `\p{Script=Greek}`}
	for name, tc := range map[string]struct {
		patterns []interface{}
		mode     string
		action   string
		failOpen bool
		refused  bool
	}{
		"a good pattern":              {good, "enforce", "block", false, false},
		"a bad one beside it":         {bad, "enforce", "block", false, true},
		"guardrails fail open":        {bad, "enforce", "block", true, false},
		"a check that only warns":     {bad, "enforce", "warn", false, false},
		"a policy that only monitors": {bad, "monitor", "block", false, false},
	} {
		t.Run(name, func(t *testing.T) {
			store := tenant.NewStore()
			store.Set("org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{FailOpen: &tc.failOpen, KeyPolicies: []*tenant.KeyGuardrailPolicy{{
				ID: "patterns", Name: "patterns", Mode: tc.mode, KeyIDs: []string{"selected"},
				Checks: map[string]*tenant.GuardrailCheck{"input-validation": {
					Enabled: true, Action: tc.action, ConfidenceThreshold: .5, Config: map[string]interface{}{"deny_patterns": tc.patterns},
				}},
			}}}})
			engine := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second}, nil)
			plugin := guardrails.NewPlugin(engine, nil, func(_ string, cfg map[string]interface{}) guardrails.Guardrail { return validation.New(cfg) }, nil, store)
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata["org_id"], rc.Metadata["auth_key_id"] = "org", "selected"
			rc.Request = &models.ChatCompletionRequest{Model: "synthetic", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}}}
			rc.Inspection = models.NewInspectionState(models.InspectionContract{Operation: "validation.test", Input: models.InspectionSupported})
			rc.Inspection.BindPrincipal("org", "selected")
			rc.Inspection.Complete(models.InspectionInput, rc.Request)
			err := plugin.AdmitSelectedRequest(context.Background(), rc)
			if !tc.refused {
				if err != nil {
					t.Fatalf("a harmless call is refused: %v", err)
				}
				return
			}
			if err == nil || err.Code != "guardrail_unavailable" || err.Status != 503 {
				t.Fatalf("a harmless call got %+v, want 503 guardrail_unavailable", err)
			}
		})
	}
}
