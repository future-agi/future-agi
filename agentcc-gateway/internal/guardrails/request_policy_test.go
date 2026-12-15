package guardrails

import (
	"context"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The X-Guardrail-Policy request header must not switch off or weaken the
// tenant rules an org admin configured. Pre-stage tenant blocks hold under
// every header value; org-level and per-key overrides still apply.
func TestRequestPolicyHeaderDoesNotReachTenantPreRules(t *testing.T) {
	for _, header := range []string{"", "disabled", "log-only", "strict"} {
		t.Run("header="+header, func(t *testing.T) {
			store := tenant.NewStore()
			store.Set("org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{Checks: map[string]*tenant.GuardrailCheck{
				"input": {Enabled: true, Action: "block", Config: map[string]interface{}{"stage": "pre"}},
			}}})
			registry := map[string]Guardrail{"input": &callbackGuardrail{name: "input", check: func(*CheckInput) *CheckResult {
				return &CheckResult{Pass: false, Score: 1, Message: "blocked by org rule"}
			}}}
			plugin := NewPlugin(nil, registry, nil, nil, store)
			rc := reflectionRC()
			defer rc.Release()
			rc.Metadata["org_id"] = "org"
			if header != "" {
				rc.Metadata["x-guardrail-policy"], rc.Metadata["key_allow_policy_override"] = header, "true"
			}
			result := plugin.ProcessRequest(context.Background(), rc)
			if result.Error == nil || result.Error.Status != http.StatusForbidden || result.Error.Code != "content_blocked" {
				t.Fatalf("tenant pre rule did not block under X-Guardrail-Policy=%q: %+v", header, result.Error)
			}
		})
	}
}

// resolvePolicy now runs for every request, not only when static pre rules
// exist. Deployments with no static pre rules used to ignore the header; they
// now refuse it from a key without the override flag and reject bad values.
func TestRequestPolicyHeaderWithZeroStaticPreRules(t *testing.T) {
	postOnly := NewEngine(config.GuardrailsConfig{DefaultTimeout: time.Second, Rules: []config.GuardrailRuleConfig{
		{Name: "output", Stage: "post", Action: "block"},
	}}, map[string]Guardrail{"output": &responseWordCheck{name: "output", word: "bad", stage: StagePost}})
	engines := map[string]*Engine{
		"no engine":       nil,
		"empty engine":    NewEngine(config.GuardrailsConfig{DefaultTimeout: time.Second}, nil),
		"post rules only": postOnly,
	}
	for engineName, engine := range engines {
		if engine != nil && engine.PreCount() != 0 {
			t.Fatalf("%s has %d pre rules", engineName, engine.PreCount())
		}
		for _, tc := range []struct {
			name, header, allow string
			status              int
			code                string
		}{
			{name: "no header"},
			{name: "valid header, override allowed", header: "log-only", allow: "true"},
			{name: "header without override flag", header: "disabled", status: http.StatusForbidden, code: "permission_denied"},
			{name: "malformed header", header: "off", allow: "true", status: http.StatusBadRequest, code: "invalid_policy"},
		} {
			t.Run(engineName+"/"+tc.name, func(t *testing.T) {
				plugin := NewPlugin(engine, nil, nil, nil, tenant.NewStore())
				rc := reflectionRC()
				defer rc.Release()
				rc.Metadata["org_id"] = "org"
				if tc.header != "" {
					rc.Metadata["x-guardrail-policy"] = tc.header
				}
				if tc.allow != "" {
					rc.Metadata["key_allow_policy_override"] = tc.allow
				}
				result := plugin.ProcessRequest(context.Background(), rc)
				if tc.status == 0 {
					if result.Error != nil || result.Action != pipeline.Continue {
						t.Fatalf("want continue, got %+v", result.Error)
					}
					return
				}
				if result.Error == nil || result.Error.Status != tc.status || result.Error.Code != tc.code {
					t.Fatalf("want %d %s, got %+v", tc.status, tc.code, result.Error)
				}
			})
		}
	}
}
