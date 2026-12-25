package guardrails

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync/atomic"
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
					// The action redact rewrites requests, so its failure withholds no
					// answer; strict makes the action block.
					refuses := tc.refuses && (stage == "pre" || tc.request == policy.RequestPolicyStrict)
					if r := run(context.Background(), input, tc.key, tc.request); r.Blocked != refuses || r.Unavailable != refuses {
						t.Errorf("%s: blocked = %v, unavailable = %v, want %v", stage, r.Blocked, r.Unavailable, refuses)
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

// secretRedactor rewrites "secret" by its own remediation, or when its action
// is redact. Its run number failRun fails.
type secretRedactor struct {
	own     bool
	failRun int32
	runs    *atomic.Int32
}

func (g secretRedactor) Name() string       { return "secret-detection" }
func (g secretRedactor) Stage() Stage       { return StagePre }
func (g secretRedactor) MutatesInput() bool { return g.own }
func (g secretRedactor) Check(_ context.Context, in *CheckInput) *CheckResult {
	if g.runs.Add(1) == g.failRun {
		return &CheckResult{Err: errors.New("synthetic")}
	}
	found := false
	for i, m := range in.Request.Messages {
		if strings.Contains(string(m.Content), "secret") {
			found = true
			if g.own || in.Action == ActionRedact {
				in.Request.Messages[i].Content = json.RawMessage(`"my ***"`)
			}
		}
	}
	if !found {
		return &CheckResult{Pass: true}
	}
	return &CheckResult{Score: 0.6, Message: "found"}
}

// What a key policy's check rewrites in a request passed through to the
// provider is written into the body sent, and the record says what was sent.
func TestKeyPolicyRedactOfAPassedThroughBody(t *testing.T) {
	for _, tc := range []struct {
		name, action     string
		own, incomplete  bool
		threshold        float64
		failRun          int32
		failOpen         bool
		sent, code, want string // the body sent, or the refusal; the outcome recorded
	}{
		{name: "redact", action: "redact", sent: `"my ***"`, want: "redacted"},
		{name: "redact, no complete view of the body", action: "redact", incomplete: true, sent: `"my ***"`, want: "redacted"},
		{name: "redact, below its threshold", action: "redact", threshold: 0.9, sent: `"my secret"`},
		{name: "remediation of its own", action: "log", own: true, sent: `"my ***"`, want: "redacted"},
		{name: "log", action: "log", sent: `"my secret"`, want: "logged"},
		{name: "fails on the body", action: "redact", failRun: 2, code: "guardrail_unavailable", want: "blocked"},
		{name: "fails on the body, fail_open", action: "redact", failRun: 2, failOpen: true, sent: `"my secret"`, want: "logged"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			policy := &tenant.KeyGuardrailPolicy{ID: "p", Name: "P", Mode: "enforce", KeyIDs: []string{"key-a"}, Checks: map[string]*tenant.GuardrailCheck{
				"secret-detection": {Enabled: true, Action: tc.action, ConfidenceThreshold: tc.threshold}}}
			p := keyTestPlugin(&tenant.GuardrailConfig{FailOpen: &tc.failOpen, KeyPolicies: []*tenant.KeyGuardrailPolicy{policy}},
				map[string]Guardrail{"secret-detection": secretRedactor{own: tc.own, failRun: tc.failRun, runs: &atomic.Int32{}}})
			wire := &kpWire{}
			rc := kpWireContext("my secret", wire)
			defer rc.Release()
			if tc.incomplete {
				rc.GuardrailInputUnsupported = "synthetic"
			}
			res := p.ProcessRequest(context.Background(), rc)
			if tc.code != "" {
				if res.Error == nil || res.Error.Code != tc.code || wire.sent != `"my secret"` {
					t.Fatalf("reply %+v, want %s", res.Error, tc.code)
				}
			} else if res.Error != nil || wire.sent != tc.sent {
				t.Fatalf("sent %s, reply %+v; want %s", wire.sent, res.Error, tc.sent)
			}
			if tc.want == "" && len(rc.GuardrailResults) == 0 {
				return
			}
			if len(rc.GuardrailResults) != 1 || rc.GuardrailResults[0].Outcome != tc.want {
				t.Errorf("record %+v, want the outcome %q", rc.GuardrailResults, tc.want)
			}
		})
	}
}
