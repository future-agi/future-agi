package server

import (
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A threshold outside 0 to 1, or a check or key policy without content, does
// not keep the rest of an organization's config away: the push is taken, as in
// v1.68, and the threshold is stored as it was sent. That also holds for a push
// that turns such a check off.
func TestOrgConfigPushTakesStoredGuardrailValues(t *testing.T) {
	cases := []struct {
		name      string
		body      string
		threshold float64
		enabled   bool
	}{
		{
			name:      "threshold above one",
			body:      `{"model_map":{"alias":"gpt-4o"},"guardrails":{"checks":{"pii-detection":{"enabled":true,"action":"block","confidence_threshold":50}}}}`,
			threshold: 50,
			enabled:   true,
		},
		{
			name:      "threshold above one, check off",
			body:      `{"model_map":{"alias":"gpt-4o"},"guardrails":{"checks":{"pii-detection":{"enabled":false,"action":"block","confidence_threshold":50}}}}`,
			threshold: 50,
		},
		{
			name:      "negative threshold",
			body:      `{"model_map":{"alias":"gpt-4o"},"guardrails":{"checks":{"pii-detection":{"enabled":true,"action":"block","confidence_threshold":-0.1}}}}`,
			threshold: -0.1,
			enabled:   true,
		},
		{
			name: "null check",
			body: `{"model_map":{"alias":"gpt-4o"},"guardrails":{"checks":{"pii-detection":null}}}`,
		},
		{
			name: "null key policy",
			body: `{"model_map":{"alias":"gpt-4o"},"guardrails":{"key_policies":[null]}}`,
		},
		{
			name: "null check of a key policy",
			body: `{"model_map":{"alias":"gpt-4o"},"guardrails":{"key_policies":[{"id":"p1","name":"p1","mode":"enforce","key_ids":["k1"],"checks":{"pii-detection":null}}]}}`,
		},
	}

	for _, bulk := range []bool{false, true} {
		mode := "put"
		if bulk {
			mode = "bulk"
		}
		for _, tc := range cases {
			t.Run(mode+"/"+tc.name, func(t *testing.T) {
				store := tenant.NewStore()
				h := NewOrgConfigHandlers(store, "synthetic-admin", nil)
				rec := r5SubmitOrgConfig(h, []byte(tc.body), bulk)
				if rec.Code != http.StatusOK {
					t.Fatalf("status = %d, want 200; body = %s", rec.Code, rec.Body.String())
				}
				cfg := store.Get("synthetic-org")
				if cfg == nil || cfg.ModelMap["alias"] != "gpt-4o" {
					t.Fatalf("the rest of the config did not arrive: %+v", cfg)
				}
				if check := cfg.Guardrails.Checks["pii-detection"]; tc.threshold != 0 &&
					(check == nil || check.ConfidenceThreshold != tc.threshold || check.Enabled != tc.enabled) {
					t.Errorf("check = %+v, want threshold %v, enabled %v", check, tc.threshold, tc.enabled)
				}
			})
		}
	}
}
