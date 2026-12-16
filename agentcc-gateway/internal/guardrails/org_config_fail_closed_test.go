package guardrails_test

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	g "github.com/futureagi/agentcc-gateway/internal/guardrails"
	fi "github.com/futureagi/agentcc-gateway/internal/guardrails/futureagi"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/webhook"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Organization guardrails with fail_open=true must still block configuration
// errors (such as missing eval_id or credentials) with guardrail_misconfigured,
// while continuing to admit real provider timeouts.
func TestOrgGuardrailConfigErrorNeverFailsOpen(t *testing.T) {
	yes := true

	runOrgCheck := func(t *testing.T, name string, check g.Guardrail, timeoutMs int) pipeline.PluginResult {
		t.Helper()
		registry := map[string]g.Guardrail{name: check}
		store := tenant.NewStore()
		store.Set("org-fail-open", &tenant.OrgConfig{
			Guardrails: &tenant.GuardrailConfig{
				FailOpen:  &yes,
				TimeoutMs: timeoutMs,
				Checks: map[string]*tenant.GuardrailCheck{
					name: {
						Enabled:             true,
						Action:              "block",
						ConfidenceThreshold: 0.5,
					},
				},
			},
		})
		cfg := config.GuardrailsConfig{
			Enabled:        true,
			FailOpen:       true,
			DefaultTimeout: 2 * time.Second,
		}
		p := g.NewPlugin(g.NewEngine(cfg, registry), registry, nil, nil, store)

		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.Metadata["org_id"] = "org-fail-open"
		rc.Request = &models.ChatCompletionRequest{
			Model: "gpt-4o",
			Messages: []models.Message{
				{Role: "user", Content: json.RawMessage(`"hello"`)},
			},
		}
		return p.ProcessRequest(context.Background(), rc)
	}

	t.Run("missing eval_id blocks despite fail_open=true", func(t *testing.T) {
		check := fi.New("fi-missing-eval", map[string]interface{}{
			"api_key":    "synthetic-api-key",
			"secret_key": "synthetic-secret-key",
		}, nil)

		outcome := runOrgCheck(t, "fi-missing-eval", check, 500)
		if outcome.Action == pipeline.Continue || outcome.Error == nil {
			t.Fatalf("expected misconfigured guardrail to block under fail_open=true, got action=%v err=%v", outcome.Action, outcome.Error)
		}
		if outcome.Error.Status != http.StatusServiceUnavailable || outcome.Error.Code != "guardrail_misconfigured" {
			t.Errorf("error = %d %q, want 503 guardrail_misconfigured", outcome.Error.Status, outcome.Error.Code)
		}
	})

	t.Run("missing credentials block despite fail_open=true", func(t *testing.T) {
		check := fi.New("fi-missing-keys", map[string]interface{}{
			"eval_id": "toxicity",
		}, nil)

		outcome := runOrgCheck(t, "fi-missing-keys", check, 500)
		if outcome.Action == pipeline.Continue || outcome.Error == nil {
			t.Fatalf("expected misconfigured guardrail to block under fail_open=true, got action=%v err=%v", outcome.Action, outcome.Error)
		}
		if outcome.Error.Status != http.StatusServiceUnavailable || outcome.Error.Code != "guardrail_misconfigured" {
			t.Errorf("error = %d %q, want 503 guardrail_misconfigured", outcome.Error.Status, outcome.Error.Code)
		}
	})

	t.Run("provider timeout still admits under fail_open=true", func(t *testing.T) {
		release := make(chan struct{})
		slow := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			select {
			case <-release:
			case <-r.Context().Done():
			}
		}))
		defer slow.Close()
		defer close(release)

		check := webhook.NewConfigFileRule("slow-webhook", map[string]interface{}{
			"url": slow.URL,
		})

		outcome := runOrgCheck(t, "slow-webhook", check, 30)
		if outcome.Action != pipeline.Continue || outcome.Error != nil {
			t.Fatalf("expected timed-out guardrail to admit under fail_open=true, got action=%v err=%v", outcome.Action, outcome.Error)
		}
	})
}
