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

// A failed check whose action is redact refuses the request, regardless of fail_open.
func TestFailedRedactIgnoresFailOpen(t *testing.T) {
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
					if refused := res.Error != nil; refused != tc.refuses {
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
			{name: "fail_open", action: "redact", failOpen: true, refuses: true},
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
// is redact. Its run number failRun fails, by its own configuration when
// misconfigured is set.
type secretRedactor struct {
	own           bool
	failRun       int32
	misconfigured bool
	runs          *atomic.Int32
}

func (g secretRedactor) Name() string       { return "secret-detection" }
func (g secretRedactor) Stage() Stage       { return StagePre }
func (g secretRedactor) MutatesInput() bool { return g.own }
func (g secretRedactor) Check(_ context.Context, in *CheckInput) *CheckResult {
	if g.runs.Add(1) == g.failRun {
		if g.misconfigured {
			return ConfigurationFailure("synthetic")
		}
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

// kpWireBody is a kpWire whose body can be read again to confirm the rewrite.
type kpWireBody struct{ kpWire }

func (w *kpWireBody) Body() []byte { return []byte(w.sent) }

// What a key policy's check rewrites in a request passed through to the
// provider is written into the body sent, and the record says what was sent.
// The check runs on the policy's projection (run 1), on the body (2), and on
// the projection again to confirm that the body holds the rewrite (3).
func TestKeyPolicyRedactOfAPassedThroughBody(t *testing.T) {
	for _, tc := range []struct {
		name, action     string
		own, incomplete  bool
		threshold        float64
		failRun          int32
		failOpen         bool
		misconfigured    bool
		sent, code, want string // the body sent, or the refusal; the outcome recorded
	}{
		{name: "redact", action: "redact", sent: `"my ***"`, want: "redacted"},
		{name: "redact, no complete view of the body", action: "redact", incomplete: true, sent: `"my ***"`, want: "redacted"},
		{name: "redact, below its threshold", action: "redact", threshold: 0.9, sent: `"my secret"`},
		{name: "remediation of its own", action: "log", own: true, sent: `"my ***"`, want: "redacted"},
		{name: "log", action: "log", sent: `"my secret"`, want: "logged"},
		{name: "fails on the projection", action: "redact", failRun: 1, code: "guardrail_unavailable", want: "blocked"},
		{name: "fails on the projection, fail_open", action: "redact", failRun: 1, failOpen: true, code: "guardrail_unavailable", want: "blocked"},
		{name: "fails on the body", action: "redact", failRun: 2, code: "guardrail_unavailable", want: "blocked"},
		{name: "fails on the body, fail_open", action: "redact", failRun: 2, failOpen: true, code: "guardrail_unavailable", want: "blocked"},
		{name: "fails to confirm", action: "redact", failRun: 3, code: "guardrail_unavailable", want: "blocked"},
		{name: "fails to confirm, fail_open", action: "redact", failRun: 3, failOpen: true, code: "guardrail_unavailable", want: "blocked"},
		{name: "misconfigured on the projection", action: "redact", failRun: 1, misconfigured: true, code: "guardrail_misconfigured", want: "blocked"},
		{name: "misconfigured on the projection, fail_open", action: "redact", failRun: 1, misconfigured: true, failOpen: true, code: "guardrail_misconfigured", want: "blocked"},
		{name: "misconfigured when it confirms", action: "redact", failRun: 3, misconfigured: true, code: "guardrail_misconfigured", want: "blocked"},
		{name: "misconfigured when it confirms, fail_open", action: "redact", failRun: 3, misconfigured: true, failOpen: true, code: "guardrail_misconfigured", want: "blocked"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			policy := &tenant.KeyGuardrailPolicy{ID: "p", Name: "P", Mode: "enforce", KeyIDs: []string{"key-a"}, Checks: map[string]*tenant.GuardrailCheck{
				"secret-detection": {Enabled: true, Action: tc.action, ConfidenceThreshold: tc.threshold}}}
			var runs atomic.Int32
			p := keyTestPlugin(&tenant.GuardrailConfig{FailOpen: &tc.failOpen, KeyPolicies: []*tenant.KeyGuardrailPolicy{policy}},
				map[string]Guardrail{"secret-detection": secretRedactor{own: tc.own, failRun: tc.failRun, misconfigured: tc.misconfigured, runs: &runs}})
			wire := &kpWireBody{}
			rc := kpWireContext("my secret", &wire.kpWire)
			rc.PassThrough = wire
			defer rc.Release()
			if tc.incomplete {
				rc.GuardrailInputUnsupported = "synthetic"
			}
			res := p.ProcessRequest(context.Background(), rc)
			if runs.Load() < tc.failRun {
				t.Fatalf("the check ran %d times, want its run %d to fail", runs.Load(), tc.failRun)
			}
			if tc.code != "" {
				if res.Error == nil || res.Error.Code != tc.code {
					t.Fatalf("reply %+v, want %s", res.Error, tc.code)
				}
			} else if res.Error != nil || wire.sent != tc.sent {
				t.Fatalf("sent %s, reply %+v; want %s", wire.sent, res.Error, tc.sent)
			}
			if tc.want == "" && len(rc.GuardrailResults) == 0 {
				return
			}
			if len(rc.GuardrailResults) != 1 || rc.GuardrailResults[0].Outcome != tc.want {
				t.Fatalf("record %+v, want the outcome %q", rc.GuardrailResults, tc.want)
			}
		})
	}
}

// A check that rewrites by its own remediation, failed, and was let go on
// under fail_open keeps no other check of the policy from writing its rewrite.
func TestKeyPolicyRedactBesideAFailedOne(t *testing.T) {
	for _, mode := range []string{"sequential", "parallel"} {
		for failRun := int32(1); failRun <= 2; failRun++ {
			t.Run(fmt.Sprintf("%s, run %d fails", mode, failRun), func(t *testing.T) {
				failOpen, check := true, &tenant.GuardrailCheck{Enabled: true, Action: "redact"}
				policy := &tenant.KeyGuardrailPolicy{ID: "p", Name: "P", Mode: "enforce", KeyIDs: []string{"key-a"},
					Checks: map[string]*tenant.GuardrailCheck{"a-a-reads": {Enabled: true, Action: "log"}, "a-fails": {Enabled: true, Action: "log"}, "secret-detection": check}}
				p := keyTestPlugin(&tenant.GuardrailConfig{FailOpen: &failOpen, PipelineMode: mode, KeyPolicies: []*tenant.KeyGuardrailPolicy{policy}},
					map[string]Guardrail{"a-a-reads": secretRedactor{runs: &atomic.Int32{}}, "a-fails": secretRedactor{own: true, failRun: failRun, runs: &atomic.Int32{}}, "secret-detection": secretRedactor{runs: &atomic.Int32{}}})
				wire := &kpWireBody{}
				rc := kpWireContext("my secret", &wire.kpWire)
				rc.PassThrough = wire
				defer rc.Release()
				if res := p.ProcessRequest(context.Background(), rc); res.Error != nil || wire.sent != `"my ***"` {
					t.Fatalf("sent %s, reply %+v; want the second check's rewrite", wire.sent, res.Error)
				}
				got := map[string]string{}
				for _, r := range rc.GuardrailResults {
					got[r.Name] = r.Outcome
				}
				if got["a-a-reads"] != "logged" || got["a-fails"] != "logged" || got["secret-detection"] != "redacted" {
					t.Errorf("record %v, want secret-detection redacted and the others logged", got)
				}
			})
		}
	}
}

// A realtime session cannot rewrite text, so a check whose action redact is in
// effect on what the client sends refuses it before the dial.
func TestRealtimeSessionIsRefusedUnderRedact(t *testing.T) {
	redact := &tenant.GuardrailCheck{Enabled: true, Action: "redact"}
	rule := config.GuardrailRuleConfig{Name: "secret-detection", Stage: "pre", Action: "redact"}
	async, post := rule, rule
	async.Mode, post.Stage = "async", "post"
	unbuilt, unbuiltAsync := rule, async
	unbuilt.Name, unbuiltAsync.Name = "not-registered", "not-registered"
	key := func(mode string, c *tenant.GuardrailCheck) *tenant.GuardrailConfig {
		return &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{{ID: "p", Name: "P", Mode: mode, KeyIDs: []string{"key-a"},
			Checks: map[string]*tenant.GuardrailCheck{"secret-detection": c}}}}
	}
	org := func(c *tenant.GuardrailCheck) *tenant.GuardrailConfig {
		return &tenant.GuardrailConfig{Checks: map[string]*tenant.GuardrailCheck{"secret-detection": c}}
	}
	for _, tc := range []struct {
		name, header string
		rules        []config.GuardrailRuleConfig
		org          *tenant.GuardrailConfig
		own, refuses bool
		readable     RealtimeText
	}{
		{name: "rule", rules: []config.GuardrailRuleConfig{rule}, refuses: true},
		{name: "rule, async", rules: []config.GuardrailRuleConfig{async}},
		{name: "rule that cannot be built", rules: []config.GuardrailRuleConfig{unbuilt}, refuses: true},
		{name: "rule that cannot be built, async", rules: []config.GuardrailRuleConfig{unbuiltAsync}},
		{name: "rule on answers", rules: []config.GuardrailRuleConfig{post}},
		{name: "rule, the request says log-only", header: "log-only", rules: []config.GuardrailRuleConfig{rule}},
		{name: "rule, the org turns it off", rules: []config.GuardrailRuleConfig{rule}, org: org(&tenant.GuardrailCheck{Action: "redact"})},
		{name: "org", org: org(redact), refuses: true},
		{name: "org, a check that cannot be built", org: &tenant.GuardrailConfig{Checks: map[string]*tenant.GuardrailCheck{"not-registered": redact}}, refuses: true},
		{name: "org, fail_open", org: &tenant.GuardrailConfig{FailOpen: new(true), Checks: org(redact).Checks}, refuses: true},
		{name: "org, the request says log-only", header: "log-only", org: org(redact)},
		{name: "org, disabled", org: org(&tenant.GuardrailCheck{Action: "redact"})},
		{name: "org, only audio from the client", org: org(redact), readable: RealtimeText{StagePost: true}, refuses: true},
		{name: "org, remediation of its own", own: true, org: org(&tenant.GuardrailCheck{Enabled: true, Action: "log"})},
		{name: "key policy", org: key("enforce", redact), refuses: true},
		{name: "key policy, Monitor", org: key("monitor", redact)},
		{name: "key policy, disabled", org: key("enforce", &tenant.GuardrailCheck{Action: "redact"})},
		{name: "key policy, log", org: key("enforce", &tenant.GuardrailCheck{Enabled: true, Action: "log"})},
		{name: "key policy, only audio from the client", org: key("enforce", redact), readable: RealtimeText{StagePost: true}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			registry := map[string]Guardrail{"secret-detection": secretRedactor{own: tc.own, runs: &atomic.Int32{}}}
			store := tenant.NewStore()
			store.Set("org", &tenant.OrgConfig{Guardrails: tc.org})
			p := NewPlugin(NewEngine(config.GuardrailsConfig{Rules: tc.rules}, registry), registry, nil, nil, store)
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata["org_id"], rc.Metadata["auth_key_id"] = "org", "key-a"
			rc.Metadata["x-guardrail-policy"], rc.Metadata["key_allow_policy_override"] = tc.header, "true"
			if tc.readable == (RealtimeText{}) {
				tc.readable = RealtimeTextBoth
			}
			_, err := p.BindRealtime(rc, tc.readable)
			if refused := err != nil; refused != tc.refuses || refused && (err.Status != 403 || err.Code != "realtime_guardrail_unsupported") {
				t.Fatalf("reply %+v, want refused = %v", err, tc.refuses)
			}
		})
	}
}

// The action redact rewrites requests: a check on the answer that cannot run
// withholds no answer.
func TestRedactOnAnswersWithholdsNothing(t *testing.T) {
	check := &tenant.GuardrailCheck{Enabled: true, Action: "redact"}
	failed := &CheckResult{Err: errors.New("synthetic")}
	for stage, blocks := range map[Stage]bool{StagePre: true, StagePost: false} {
		c := orgCheck{name: "x", check: check, action: ActionRedact, g: unavailableKeyPolicyCheck{name: "x", stage: stage}}
		if got := orgCheckBlocks(c, failed); got != blocks {
			t.Errorf("stage %v: blocks = %v, want %v", stage, got, blocks)
		}
	}
}

// Only the checks of an Enforce policy that rewrite for their action refuse a
// request no check can read; pii-detection's own remediation does not.
func TestRedactingKeyChecks(t *testing.T) {
	for _, tc := range []struct {
		name, mode, action string
		check              Guardrail
		want               int
	}{
		{"redact", "enforce", "redact", secretRedactor{runs: &atomic.Int32{}}, 1},
		{"Monitor", "monitor", "redact", secretRedactor{runs: &atomic.Int32{}}, 0},
		{"log", "enforce", "log", secretRedactor{runs: &atomic.Int32{}}, 0},
		{"a remediation that always applies", "enforce", "redact", kpWireRewriter{}, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			policy := &tenant.KeyGuardrailPolicy{ID: "p", Name: "P", Mode: tc.mode, KeyIDs: []string{"key-a"},
				Checks: map[string]*tenant.GuardrailCheck{"secret-detection": {Enabled: true, Action: tc.action}}}
			p := keyTestPlugin(&tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{policy}}, map[string]Guardrail{"secret-detection": tc.check})
			rc := kpWireContext("my secret", &kpWire{})
			defer rc.Release()
			if got := p.redactingKeyChecks(context.Background(), rc); len(got) != tc.want {
				t.Errorf("redacting checks %v, want %d", got, tc.want)
			}
		})
	}
}

func TestRewritingPreNamesSyncRedactOnly(t *testing.T) {
	registry := map[string]Guardrail{"secret-detection": secretRedactor{runs: &atomic.Int32{}}}
	for mode, want := range map[string]int{"sync": 1, "async": 0} {
		e := NewEngine(config.GuardrailsConfig{Rules: []config.GuardrailRuleConfig{{Name: "secret-detection", Stage: "pre", Mode: mode, Action: "redact"}}}, registry)
		if got := e.RewritingPre(nil, policy.RequestPolicyNone); len(got) != want {
			t.Errorf("%s: %v, want %d", mode, got, want)
		}
	}
}
