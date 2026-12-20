package guardrails_test

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	g "github.com/futureagi/agentcc-gateway/internal/guardrails"
	fi "github.com/futureagi/agentcc-gateway/internal/guardrails/futureagi"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A Future AGI check with no eval id fails closed with the same 503 as any
// unavailable check, but answers guardrail_misconfigured. Every other
// execution failure keeps guardrail_unavailable.
func TestMissingEvalIDRepliesMisconfigured(t *testing.T) {
	for _, tc := range []struct {
		name  string
		check func() g.Guardrail
		code  string
	}{
		{"missing-eval-id", func() g.Guardrail {
			return fi.New("check", map[string]interface{}{"base_url": "http://127.0.0.1:9", "api_key": "synthetic", "secret_key": "synthetic"}, nil)
		}, "guardrail_misconfigured"},
		{"other-failure", func() g.Guardrail {
			return acceptanceCheck{name: "check", fn: func(context.Context, *g.CheckInput) *g.CheckResult {
				return g.ExecutionFailure("synthetic outage")
			}}
		}, "guardrail_unavailable"},
	} {
		for _, mode := range []string{"org", "static"} {
			t.Run(tc.name+"/"+mode, func(t *testing.T) {
				registry := map[string]g.Guardrail{"check": tc.check()}
				cfg := config.GuardrailsConfig{DefaultTimeout: time.Second}
				store := tenant.NewStore()
				if mode == "org" {
					var gc tenant.GuardrailConfig
					if err := json.Unmarshal([]byte(`{"checks":{"check":{"enabled":true,"action":"block","confidence_threshold":0.5}}}`), &gc); err != nil {
						t.Fatal(err)
					}
					store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: &gc})
				} else {
					cfg.Rules = []config.GuardrailRuleConfig{{Name: "check", Stage: "pre", Mode: "sync", Action: "block", Threshold: 0.5}}
				}
				p := g.NewPlugin(g.NewEngine(cfg, registry), registry, nil, nil, store)

				rc := acceptanceRC()
				defer rc.Release()
				res := p.ProcessRequest(context.Background(), rc)
				if res.Action != pipeline.ShortCircuit || res.Error == nil {
					t.Fatalf("failed check admitted: %+v", res)
				}
				if res.Error.Status != http.StatusServiceUnavailable || res.Error.Code != tc.code || res.Error.Type != "guardrail" {
					t.Errorf("reply = %d %s %s, want 503 %s guardrail", res.Error.Status, res.Error.Code, res.Error.Type, tc.code)
				}
				if len(rc.GuardrailResults) == 0 || !strings.Contains(rc.GuardrailResults[0].Message, tc.code) {
					t.Errorf("recorded results %+v, want the %s classification", rc.GuardrailResults, tc.code)
				}

				w := httptest.NewRecorder()
				models.WriteError(w, res.Error)
				if w.Code != http.StatusServiceUnavailable || w.Header().Get("x-should-retry") != "false" {
					t.Errorf("written status=%d x-should-retry=%q, want 503 and false", w.Code, w.Header().Get("x-should-retry"))
				}
				var body models.ErrorResponse
				if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
					t.Fatal(err)
				}
				if body.Error.Code != tc.code {
					t.Errorf("written code = %q, want %q", body.Error.Code, tc.code)
				}
			})
		}
	}
}
