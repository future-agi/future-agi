package guardrails_test

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	g "github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/external"
	fi "github.com/futureagi/agentcc-gateway/internal/guardrails/futureagi"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/webhook"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// An organization's fail_open decides about a check that cannot run whatever
// the cause is: a timeout of its service, a key the service rejects, or a
// setting the check lacks. On, the request goes on and the log entry names the
// cause; off, a check that blocks refuses the request. The same holds for a
// key policy's check. A rule of the config file that is misconfigured refuses
// in both cases.
func TestFailOpenDecidesAboutACheckThatCannotRun(t *testing.T) {
	rejects := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusUnauthorized)
	}))
	defer rejects.Close()
	release := make(chan struct{})
	slow := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
		select {
		case <-release:
		case <-r.Context().Done():
		}
	}))
	defer slow.Close()
	defer close(release)

	const name = "check"
	checks := map[string]*tenant.GuardrailCheck{name: {Enabled: true, Action: "block", ConfidenceThreshold: 0.5}}
	for _, check := range []struct {
		cause, code string
		timeoutMs   int
		guardrail   g.Guardrail
	}{
		{"missing eval_id", "guardrail_misconfigured", 500, fi.New(name, map[string]interface{}{
			"api_key":    "synthetic-api-key",
			"secret_key": "synthetic-secret-key",
		}, nil)},
		{"missing credentials", "guardrail_misconfigured", 500, fi.New(name, map[string]interface{}{"eval_id": "toxicity"}, nil)},
		{"rejected key", "guardrail_misconfigured", 2000, external.NewConfigFileRule(name, map[string]interface{}{
			"provider": "lakera", "endpoint": rejects.URL, "api_key": "synthetic-api-key",
		})},
		{"timeout", "guardrail_unavailable", 30, webhook.NewConfigFileRule(name, map[string]interface{}{"url": slow.URL})},
	} {
		for _, owner := range []string{"organization", "key policy", "config file"} {
			for _, failOpen := range []bool{true, false} {
				t.Run(fmt.Sprintf("%s/%s/fail_open=%v", check.cause, owner, failOpen), func(t *testing.T) {
					registry := map[string]g.Guardrail{name: check.guardrail}
					org := &tenant.GuardrailConfig{FailOpen: &failOpen, TimeoutMs: check.timeoutMs}
					var rules config.GuardrailsConfig
					switch owner {
					case "organization":
						org.Checks = checks
					case "key policy":
						org.KeyPolicies = []*tenant.KeyGuardrailPolicy{{ID: "p", Name: "P", Mode: "enforce", KeyIDs: []string{"key-a"}, Checks: checks}}
					case "config file":
						rules = config.GuardrailsConfig{Enabled: true, FailOpen: failOpen, Rules: []config.GuardrailRuleConfig{{
							Name: name, Stage: "pre", Mode: "sync", Action: "block", Threshold: 0.5, Timeout: time.Duration(check.timeoutMs) * time.Millisecond,
						}}}
					}
					store := tenant.NewStore()
					store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: org})
					p := g.NewPlugin(g.NewEngine(rules, registry), registry, nil, nil, store)

					rc := models.AcquireRequestContext()
					defer rc.Release()
					rc.Metadata["org_id"] = "synthetic-org"
					rc.Metadata["auth_key_id"] = "key-a"
					rc.Request = &models.ChatCompletionRequest{Model: "synthetic-model", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}}}
					rc.Inspection = models.NewInspectionState(models.InspectionContract{
						Operation: "chat.completions", Input: models.InspectionSupported, Output: models.InspectionSupported,
					})
					rc.Inspection.BindPrincipal("synthetic-org", "key-a")
					rc.Inspection.Complete(models.InspectionInput, rc.Request)

					res := p.ProcessRequest(context.Background(), rc)
					goesOn, outcome := failOpen, "blocked"
					if owner == "config file" && check.code == "guardrail_misconfigured" {
						goesOn = false
					}
					if goesOn {
						outcome = "logged"
						if res.Action != pipeline.Continue || res.Error != nil {
							t.Fatalf("action=%v err=%+v, want the request to go on", res.Action, res.Error)
						}
					} else if res.Error == nil || res.Error.Status != http.StatusServiceUnavailable || res.Error.Code != check.code {
						t.Fatalf("err=%+v, want 503 %s", res.Error, check.code)
					}
					if len(rc.GuardrailResults) != 1 {
						t.Fatalf("record %+v, want one entry", rc.GuardrailResults)
					}
					if got := rc.GuardrailResults[0]; !strings.Contains(got.Message, check.code) || owner != "config file" && got.Outcome != outcome {
						t.Errorf("record %+v, want the outcome %s and the cause %s", got, outcome, check.code)
					}
				})
			}
		}
	}
}
