package server

import (
	"math"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestOrgConfigGuardrailValidation_RejectsNullChecksAndInvalidThresholds(t *testing.T) {
	cases := []struct {
		name string
		body string
		want string
	}{
		{
			name: "null org check",
			body: `{"guardrails":{"checks":{"pii-detection":null}}}`,
			want: "must not be null",
		},
		{
			name: "negative confidence threshold",
			body: `{"guardrails":{"checks":{"pii-detection":{"enabled":true,"action":"block","confidence_threshold":-0.1}}}}`,
			want: "must be finite and in [0, 1]",
		},
		{
			name: "confidence threshold above one",
			body: `{"guardrails":{"checks":{"pii-detection":{"enabled":true,"action":"block","confidence_threshold":1.5}}}}`,
			want: "must be finite and in [0, 1]",
		},
		{
			name: "null key policy",
			body: `{"guardrails":{"key_policies":[null]}}`,
			want: "must not be null",
		},
		{
			name: "null key policy check",
			body: `{"guardrails":{"key_policies":[{"id":"p1","name":"p1","mode":"enforce","key_ids":["k1"],"checks":{"pii-detection":null}}]}}`,
			want: "must not be null",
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
				if rec.Code != http.StatusBadRequest {
					t.Fatalf("status = %d, want 400; body = %s", rec.Code, rec.Body.String())
				}
				if !strings.Contains(rec.Body.String(), tc.want) {
					t.Fatalf("body = %q, want substring %q", rec.Body.String(), tc.want)
				}
			})
		}
	}
}

func TestValidateConfidenceThreshold_RejectsNonFinite(t *testing.T) {
	for _, bad := range []float64{math.NaN(), math.Inf(1), math.Inf(-1), -0.01, 1.01} {
		if err := validateConfidenceThreshold(bad); err == nil {
			t.Errorf("validateConfidenceThreshold(%v) = nil, want error", bad)
		}
	}
	for _, good := range []float64{0, 0.5, 1} {
		if err := validateConfidenceThreshold(good); err != nil {
			t.Errorf("validateConfidenceThreshold(%v) = %v, want nil", good, err)
		}
	}
}
