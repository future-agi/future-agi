package guardrails_test

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	g "github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// assertCheckReported fails unless "check" was logged and counted want times.
func assertCheckReported(t *testing.T, buf *bytes.Buffer, counter *fakeCounter, want int) {
	t.Helper()
	records := misconfiguredLogs(t, buf)
	if len(records) != want || counter.count() != want {
		t.Fatalf("reported %d logs, %d counts; want %d of each", len(records), counter.count(), want)
	}
	for _, record := range records {
		if record["guardrail"] != "check" || record["reason"] != g.ErrGuardrailMisconfigured.Error() {
			t.Fatalf("unexpected record: %v", record)
		}
	}
}

// A misconfigured org check whose action is warn or log lets the request
// through in every mode. It is reported once per request in every mode too:
// block mode and fail_open=false refuse it, yet must not hide it.
func TestNonBlockingMisconfiguredOrgCheckIsReported(t *testing.T) {
	for _, mode := range []string{g.MisconfiguredWarn, g.MisconfiguredBlock} {
		for _, failOpen := range []bool{true, false} {
			for _, action := range []string{"warn", "log"} {
				t.Run(fmt.Sprintf("%s/fail_open=%v/action=%s", mode, failOpen, action), func(t *testing.T) {
					raw := fmt.Sprintf(`{"fail_open":%v,"checks":{"check":{"enabled":true,"action":%q,"confidence_threshold":0.5}}}`, failOpen, action)
					var gc tenant.GuardrailConfig
					if err := json.Unmarshal([]byte(raw), &gc); err != nil {
						t.Fatal(err)
					}
					store := tenant.NewStore()
					store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: &gc})
					counter := &fakeCounter{}
					engine := g.NewEngine(config.GuardrailsConfig{MisconfiguredAction: mode, DefaultTimeout: time.Second}, nil)
					engine.SetMetrics(counter)
					check := acceptanceCheck{name: "check", fn: func(context.Context, *g.CheckInput) *g.CheckResult {
						return misconfiguredResult()
					}}
					p := g.NewPlugin(engine, map[string]g.Guardrail{"check": check}, nil, nil, store)
					logs := captureLogs(t)

					for range 2 {
						assertDecision(t, p, false, 0)
					}
					assertCheckReported(t, logs, counter, 2)
				})
			}
		}
	}
}

// The same for a static rule whose action is warn or log.
func TestNonBlockingMisconfiguredEngineRuleIsReported(t *testing.T) {
	for _, mode := range []string{g.MisconfiguredWarn, g.MisconfiguredBlock} {
		for _, failOpen := range []bool{true, false} {
			for _, action := range []string{"warn", "log"} {
				t.Run(fmt.Sprintf("%s/fail_open=%v/action=%s", mode, failOpen, action), func(t *testing.T) {
					counter := &fakeCounter{}
					check := acceptanceCheck{name: "check", fn: func(context.Context, *g.CheckInput) *g.CheckResult {
						return misconfiguredResult()
					}}
					engine := g.NewEngine(config.GuardrailsConfig{
						Enabled:             true,
						FailOpen:            failOpen,
						MisconfiguredAction: mode,
						DefaultTimeout:      time.Second,
						Rules: []config.GuardrailRuleConfig{
							{Name: "check", Stage: "pre", Mode: "sync", Action: action, Threshold: 0.5},
						},
					}, map[string]g.Guardrail{"check": check})
					engine.SetMetrics(counter)
					logs := captureLogs(t)

					for range 2 {
						result := engine.RunPre(context.Background(), &g.CheckInput{
							Request:  &models.ChatCompletionRequest{Model: "gpt-4o"},
							Metadata: map[string]string{"org_id": "synthetic-org"},
						}, nil, policy.RequestPolicyNone)
						if result.Blocked {
							t.Fatal("a check whose action does not block refused the request")
						}
					}
					assertCheckReported(t, logs, counter, 2)
				})
			}
		}
	}
}

// An outage on a check whose action does not block is not reported as a
// misconfiguration.
func TestNonBlockingOutageIsNotReported(t *testing.T) {
	for _, mode := range []string{g.MisconfiguredWarn, g.MisconfiguredBlock} {
		for _, failOpen := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s/fail_open=%v", mode, failOpen), func(t *testing.T) {
				raw := fmt.Sprintf(`{"fail_open":%v,"checks":{"check":{"enabled":true,"action":"warn","confidence_threshold":0.5}}}`, failOpen)
				var gc tenant.GuardrailConfig
				if err := json.Unmarshal([]byte(raw), &gc); err != nil {
					t.Fatal(err)
				}
				store := tenant.NewStore()
				store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: &gc})
				counter := &fakeCounter{}
				engine := g.NewEngine(config.GuardrailsConfig{MisconfiguredAction: mode, DefaultTimeout: time.Second}, nil)
				engine.SetMetrics(counter)
				check := acceptanceCheck{name: "check", fn: func(context.Context, *g.CheckInput) *g.CheckResult {
					return outageResult()
				}}
				p := g.NewPlugin(engine, map[string]g.Guardrail{"check": check}, nil, nil, store)
				logs := captureLogs(t)

				assertDecision(t, p, false, 0)
				assertCheckReported(t, logs, counter, 0)
			})
		}
	}
}
