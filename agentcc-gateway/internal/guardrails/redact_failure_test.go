package guardrails

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// failingRedactor can redact a request, and fails in one of three ways.
type failingRedactor struct{ failure string }

func (g failingRedactor) Name() string       { return "secret-detection" }
func (g failingRedactor) Stage() Stage       { return StagePre }
func (g failingRedactor) MutatesInput() bool { return false }
func (g failingRedactor) Check(ctx context.Context, _ *CheckInput) *CheckResult {
	switch g.failure {
	case "timeout":
		<-ctx.Done()
		return &CheckResult{Err: ctx.Err()}
	case "panic":
		panic("synthetic")
	}
	return &CheckResult{Err: errors.New("synthetic")}
}

var redactFailures = []string{"timeout", "error", "panic"}

// A failed check whose action is redact follows fail_open, as block does.
func TestFailedRedactFollowsFailOpen(t *testing.T) {
	const text = `"SENSITIVE"`
	for _, failure := range redactFailures {
		for _, failOpen := range []bool{false, true} {
			g := failingRedactor{failure}
			check := map[string]*tenant.GuardrailCheck{"secret-detection": {Enabled: true, Action: "redact", ConfidenceThreshold: 1}}
			keyPolicy := func(mode string) []*tenant.KeyGuardrailPolicy {
				return []*tenant.KeyGuardrailPolicy{{ID: "p", Name: "P", Mode: mode, KeyIDs: []string{"key-a"}, Checks: check}}
			}
			for _, tc := range []struct {
				name    string
				org     *tenant.GuardrailConfig
				refuses bool
			}{
				{"organization, sequential", &tenant.GuardrailConfig{Checks: check}, true},
				{"organization, parallel", &tenant.GuardrailConfig{Checks: withPassingCheck(check), PipelineMode: "parallel"}, true},
				{"key policy, parallel", &tenant.GuardrailConfig{KeyPolicies: keyPolicy("enforce")}, true},
				{"key policy, sequential", &tenant.GuardrailConfig{KeyPolicies: keyPolicy("enforce"), PipelineMode: "sequential"}, true},
				{"key policy, monitor", &tenant.GuardrailConfig{KeyPolicies: keyPolicy("monitor")}, false},
			} {
				t.Run(fmt.Sprintf("%s, %s, fail_open %v", tc.name, failure, failOpen), func(t *testing.T) {
					tc.org.FailOpen, tc.org.TimeoutMs = &failOpen, 20
					p := keyTestPlugin(tc.org, map[string]Guardrail{"secret-detection": g, "passing": &mockGuardrail{name: "passing", stage: StagePre, result: &CheckResult{Pass: true}}})
					rc := keyTestContext("key-a")
					defer rc.Release()
					rc.Request.Messages = []models.Message{{Role: "user", Content: json.RawMessage(text)}}
					completeKeyTestContext(rc)
					res := p.ProcessRequest(context.Background(), rc)
					if refused := res.Error != nil; refused != (tc.refuses && !failOpen) {
						t.Fatalf("refused = %v: %+v", refused, res.Error)
					}
					if res.Error != nil && (res.Error.Status != 503 || res.Error.Code != "guardrail_unavailable") {
						t.Errorf("reply = %+v", res.Error)
					}
					want := "logged"
					if res.Error != nil {
						want = "blocked"
					}
					if len(rc.GuardrailResults) == 0 || rc.GuardrailResults[0].Outcome != want {
						t.Errorf("record = %+v, want the outcome %s", rc.GuardrailResults, want)
					}
				})
			}
		}
	}
}

func withPassingCheck(checks map[string]*tenant.GuardrailCheck) map[string]*tenant.GuardrailCheck {
	return map[string]*tenant.GuardrailCheck{"secret-detection": checks["secret-detection"], "passing": {Enabled: true, Action: "log"}}
}

func TestFailedRedactOfAGatewayRuleGoesByTheEffectiveAction(t *testing.T) {
	override := func(action string) *policy.Policy {
		return &policy.Policy{Overrides: map[string]policy.Override{"secret-detection": {Action: action}}}
	}
	for _, failure := range redactFailures {
		for _, tc := range []struct {
			name, action, mode string
			failOpen           bool
			key                *policy.Policy
			request            policy.RequestPolicy
			refuses            bool
		}{
			{name: "redact", action: "redact", refuses: true},
			{name: "fail_open", action: "redact", failOpen: true},
			{name: "the key's policy says log", action: "redact", key: override("log")},
			{name: "the key's policy says redact", action: "log", key: override("redact"), refuses: true},
			{name: "the request says log-only", action: "redact", request: policy.RequestPolicyLogOnly},
			{name: "the request says strict", action: "redact", request: policy.RequestPolicyStrict, refuses: true},
			{name: "async", action: "redact", mode: "async"},
			{name: "warn", action: "warn"},
		} {
			t.Run(tc.name+", "+failure, func(t *testing.T) {
				mode := tc.mode
				if mode == "" {
					mode = "sync"
				}
				for _, stage := range []string{"pre", "post"} {
					e := NewEngine(config.GuardrailsConfig{FailOpen: tc.failOpen, Rules: []config.GuardrailRuleConfig{
						{Name: "secret-detection", Stage: stage, Mode: mode, Action: tc.action, Threshold: 1, Timeout: 20 * time.Millisecond},
					}}, map[string]Guardrail{"secret-detection": failingRedactor{failure}})
					message := models.Message{Role: "user", Content: json.RawMessage(`"SENSITIVE"`)}
					input := &CheckInput{Request: &models.ChatCompletionRequest{Messages: []models.Message{message}}}
					run := e.RunPre
					if stage == "post" {
						input.Response = &models.ChatCompletionResponse{Choices: []models.Choice{{Message: message}}}
						run = e.RunPost
					}
					if r := run(context.Background(), input, tc.key, tc.request); r.Blocked != tc.refuses || r.Unavailable != tc.refuses {
						t.Errorf("%s: blocked = %v, unavailable = %v, want %v", stage, r.Blocked, r.Unavailable, tc.refuses)
					}
					if stage == "post" {
						if r := e.RunPostUnenforced(context.Background(), input, tc.key, tc.request); r.Blocked {
							t.Error("an answer that is served whatever a check says is recorded as blocked")
						}
					}
				}
			})
		}
	}
}

// A check that stands in for one that cannot run cannot redact either.
func TestRedactByACheckThatCannotRunFollowsFailOpen(t *testing.T) {
	for name, g := range map[string]Guardrail{
		"not built":         unbuiltOrgCheck{name: "secret-detection"},
		"not available":     unavailableKeyPolicyCheck{name: "secret-detection"},
		"invalid threshold": invalidSelectedThreshold{Guardrail: &mockGuardrail{name: "secret-detection"}},
	} {
		cr := g.Check(context.Background(), &CheckInput{})
		if !remediatorFailureBlocks(g, ActionRedact, cr) {
			t.Errorf("%s: a failed redact goes on", name)
		}
		if remediatorFailureBlocks(g, ActionLog, cr) || remediatorFailureBlocks(g, ActionWarn, cr) {
			t.Errorf("%s: a failed log or warn is refused", name)
		}
	}
}
