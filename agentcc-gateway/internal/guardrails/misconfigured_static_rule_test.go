package guardrails_test

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	g "github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// staticRuleCase is a static rule that can never run, with the registry the
// engine is built from and the reason its report carries.
type staticRuleCase struct {
	rule     config.GuardrailRuleConfig
	registry map[string]g.Guardrail
	reason   string
}

func staticRuleCases() map[string]staticRuleCase {
	passing := acceptanceCheck{name: "check", fn: func(context.Context, *g.CheckInput) *g.CheckResult {
		return &g.CheckResult{Pass: true}
	}}
	const skipped = "guardrail misconfigured"
	const unknown = "guardrail misconfigured: unknown provider"
	return map[string]staticRuleCase{
		"no implementation": {
			config.GuardrailRuleConfig{Name: "check", Stage: "pre", Mode: "sync", Action: "block", Threshold: 0.5},
			map[string]g.Guardrail{}, skipped,
		},
		"no implementation, async": {
			config.GuardrailRuleConfig{Name: "check", Stage: "pre", Mode: "async", Action: "block", Threshold: 0.5},
			map[string]g.Guardrail{}, skipped,
		},
		"unknown stage": {
			config.GuardrailRuleConfig{Name: "check", Stage: "synthetic-stage", Mode: "sync", Action: "block", Threshold: 0.5},
			map[string]g.Guardrail{"check": passing}, skipped,
		},
		"unknown provider, async": {
			config.GuardrailRuleConfig{Name: "check", Stage: "pre", Mode: "async", Action: "block", Threshold: 0.5},
			map[string]g.Guardrail{"check": unknownProviderCheck("check")}, unknown,
		},
	}
}

// A static rule that can never run (no implementation, an unknown stage, or
// an unknown provider, in sync or async mode) follows the gateway's
// misconfigured_action alone, whatever its fail_open: warn admits every
// request, flags each one and reports the rule once; block refuses every
// request with the unavailable 503, decided before the request goes on, and
// reports nothing.
func TestStaticRuleThatCannotRunFollowsMisconfiguredActionOnly(t *testing.T) {
	for caseName, tc := range staticRuleCases() {
		for _, action := range []string{g.MisconfiguredWarn, g.MisconfiguredBlock} {
			for _, failOpen := range []bool{true, false} {
				t.Run(fmt.Sprintf("%s/%s/fail_open=%v", caseName, action, failOpen), func(t *testing.T) {
					logs := captureLogs(t)
					counter := &fakeCounter{}
					engine := g.NewEngine(config.GuardrailsConfig{
						Enabled:             true,
						FailOpen:            failOpen,
						MisconfiguredAction: action,
						DefaultTimeout:      time.Second,
						Rules:               []config.GuardrailRuleConfig{tc.rule},
					}, tc.registry)
					engine.SetMetrics(counter)
					if engine.HasRule("check") {
						t.Fatal("a rule that can never run counts as a rule")
					}
					p := g.NewPlugin(engine, tc.registry, nil, nil, nil)

					for i := range 2 {
						result, flag, _ := requestOutcome(p)
						if action == g.MisconfiguredBlock {
							if result.Error == nil || result.Error.Status != http.StatusServiceUnavailable || result.Error.Code != "guardrail_unavailable" {
								t.Fatalf("request %d: want the unavailable refusal, got %+v", i, result)
							}
							continue
						}
						if result.Action != pipeline.Continue {
							t.Fatalf("request %d: want the request admitted, got %+v", i, result)
						}
						if flag != "1" {
							t.Fatalf("request %d: misconfigured flag = %q, want 1", i, flag)
						}
					}

					records := misconfiguredLogs(t, logs)
					if action == g.MisconfiguredBlock {
						if len(records) != 0 || counter.count() != 0 {
							t.Fatalf("reported %d logs, %d counts; want none", len(records), counter.count())
						}
						return
					}
					if len(records) != 1 || counter.count() != 1 {
						t.Fatalf("reported %d logs, %d counts; want one of each", len(records), counter.count())
					}
					if records[0]["guardrail"] != "check" || records[0]["org_id"] != "" || records[0]["reason"] != tc.reason {
						t.Fatalf("unexpected record: %v", records[0])
					}
				})
			}
		}
	}
}

// postStageOutcome runs a request through the pre stage, then its response
// through the post stage, and returns the count the plugin expected the post
// stage to leave out before it ran, the post stage's result and the flag.
func postStageOutcome(t *testing.T, p *g.GuardrailPlugin) (int, pipeline.PluginResult, string) {
	t.Helper()
	rc := acceptanceRC()
	defer rc.Release()
	if result := p.ProcessRequest(context.Background(), rc); result.Action != pipeline.Continue {
		t.Fatalf("want the request admitted, got %+v", result)
	}
	pending := p.PendingMisconfigured(rc)
	rc.Response = &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: json.RawMessage(`"synthetic output"`)}}}}
	result := p.ProcessResponse(context.Background(), rc)
	return pending, result, rc.Metadata[g.MisconfiguredMetadataKey]
}

// A post-stage static rule that can never run (its provider is unknown, or
// its name has no implementation) follows misconfigured_action too: warn lets
// the response through and flags it, and the count is known before the post
// stage runs (a stream sends its headers then); block refuses the request at
// the pre stage, before the provider is called, so a stream is refused before
// any content goes out.
func TestStaticPostRuleThatCannotRun(t *testing.T) {
	cases := map[string]map[string]g.Guardrail{
		"unknown provider":  {"check": unknownProviderCheck("check")},
		"no implementation": {},
	}
	for caseName, registry := range cases {
		for _, action := range []string{g.MisconfiguredWarn, g.MisconfiguredBlock} {
			for _, mode := range []string{"sync", "async"} {
				t.Run(caseName+"/"+action+"/"+mode, func(t *testing.T) {
					engine := g.NewEngine(config.GuardrailsConfig{
						Enabled:             true,
						FailOpen:            true,
						MisconfiguredAction: action,
						DefaultTimeout:      time.Second,
						Rules: []config.GuardrailRuleConfig{
							{Name: "check", Stage: "post", Mode: mode, Action: "block", Threshold: 0.5},
						},
					}, registry)
					p := g.NewPlugin(engine, registry, nil, nil, nil)

					if action == g.MisconfiguredBlock {
						if engine.PostCount() != 0 {
							t.Fatalf("post stage keeps %d rules, want the rule decided at the pre stage", engine.PostCount())
						}
						rc := acceptanceRC()
						defer rc.Release()
						result := p.ProcessRequest(context.Background(), rc)
						if result.Error == nil || result.Error.Status != http.StatusServiceUnavailable || result.Error.Code != "guardrail_unavailable" {
							t.Fatalf("want the unavailable refusal before the provider call, got %+v", result)
						}
						if pending := p.PendingMisconfigured(rc); pending != 0 {
							t.Fatalf("pending = %d, want 0 in block mode", pending)
						}
						return
					}
					pending, result, flag := postStageOutcome(t, p)
					if pending != 1 {
						t.Fatalf("pending = %d before the post stage, want 1", pending)
					}
					if result.Action != pipeline.Continue || flag != "1" {
						t.Fatalf("result=%+v flag=%q, want admitted and flagged once", result, flag)
					}
				})
			}
		}
	}
}
