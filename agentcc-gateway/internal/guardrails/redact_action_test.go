package guardrails

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type actionAwareRemediator struct {
	name  string
	score float64
}

func (g *actionAwareRemediator) Name() string       { return g.name }
func (g *actionAwareRemediator) Stage() Stage       { return StagePre }
func (g *actionAwareRemediator) MutatesInput() bool { return false }
func (g *actionAwareRemediator) Check(_ context.Context, input *CheckInput) *CheckResult {
	if input == nil || input.Request == nil || len(input.Request.Messages) == 0 {
		return &CheckResult{Pass: true}
	}
	var text string
	if err := json.Unmarshal(input.Request.Messages[0].Content, &text); err != nil {
		return &CheckResult{Pass: true}
	}
	if !strings.Contains(text, "SENSITIVE") {
		return &CheckResult{Pass: true}
	}
	if input.Action == ActionRedact {
		replaced := strings.ReplaceAll(text, "SENSITIVE", "[REDACTED:"+g.name+"]")
		raw, _ := json.Marshal(replaced)
		input.Request.Messages[0].Content = raw
	}
	score := g.score
	if score == 0 {
		score = 1.0
	}
	return &CheckResult{
		Pass:    false,
		Score:   score,
		Message: "matched " + g.name,
	}
}

func TestParseActionAndActionString_Redact(t *testing.T) {
	if got := parseAction("redact"); got != ActionRedact {
		t.Fatalf("parseAction(\"redact\") = %v, want ActionRedact (%v)", got, ActionRedact)
	}
	if got := actionString(ActionRedact); got != "redact" {
		t.Fatalf("actionString(ActionRedact) = %q, want \"redact\"", got)
	}
	if got := parseAction("block"); got != ActionBlock {
		t.Fatalf("parseAction(\"block\") = %v, want ActionBlock", got)
	}
	if got := parseAction("warn"); got != ActionWarn {
		t.Fatalf("parseAction(\"warn\") = %v, want ActionWarn", got)
	}
	if got := parseAction("log"); got != ActionLog {
		t.Fatalf("parseAction(\"log\") = %v, want ActionLog", got)
	}
}

func TestGuardrailOutcome_NotPIIOnlyAndHonestOnPassThrough(t *testing.T) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Request = &models.ChatCompletionRequest{}

	msg, outcome := guardrailOutcome(rc, &CheckResult{Message: "Secrets detected: openai_key (1 found)", InputRewritten: true, WireRewritten: true}, ActionRedact)
	if outcome != "redacted" || msg != "Secrets detected: openai_key (1 found)" {
		t.Fatalf("wire-backed redact got (%q, %q), want (message, \"redacted\")", msg, outcome)
	}

	// Rewrite on an inspection projection without wire write-back must report logged + passThroughNote.
	projMsg, projOutcome := guardrailOutcome(rc, &CheckResult{Message: "Secrets detected: openai_key (1 found)", InputRewritten: true, WireRewritten: false}, ActionRedact)
	if projOutcome != "logged" || !strings.Contains(projMsg, passThroughNote) {
		t.Fatalf("projection-only redact got (%q, %q), want logged + passThroughNote", projMsg, projOutcome)
	}

	// Non-remediator or error with ActionRedact must not claim "redacted".
	_, nonRewritten := guardrailOutcome(rc, &CheckResult{Message: "no rewrite", InputRewritten: false}, ActionRedact)
	if nonRewritten != "logged" {
		t.Fatalf("non-rewritten ActionRedact outcome = %q, want \"logged\"", nonRewritten)
	}

	// InspectionOnly / pass-through must report logged with pass-through note.
	rc.GuardrailInspectionOnly = true
	ptMsg, ptOutcome := guardrailOutcome(rc, &CheckResult{Message: "Secrets detected: openai_key (1 found)", InputRewritten: true}, ActionRedact)
	if ptOutcome != "logged" || !strings.Contains(ptMsg, passThroughNote) {
		t.Fatalf("pass-through redact got (%q, %q), want logged + passThroughNote", ptMsg, ptOutcome)
	}

	// Nil RequestContext must not panic and must not claim "redacted".
	_, nilOutcome := guardrailOutcome(nil, &CheckResult{Message: "msg", InputRewritten: true}, ActionRedact)
	if nilOutcome != "logged" {
		t.Fatalf("nil rc outcome = %q, want \"logged\"", nilOutcome)
	}
}

func TestEngine_ActionRedactAndPolicyOverrides(t *testing.T) {
	g := &actionAwareRemediator{name: "secret-detection", score: 0.9}
	cfg := config.GuardrailsConfig{
		Enabled:        true,
		DefaultTimeout: time.Second,
		Rules: []config.GuardrailRuleConfig{
			{Name: "secret-detection", Stage: "pre", Mode: "sync", Action: "redact", Threshold: 0.5},
		},
	}
	engine := NewEngine(cfg, map[string]Guardrail{"secret-detection": g})

	makeReqInput := func(text string) *CheckInput {
		raw, _ := json.Marshal(text)
		return &CheckInput{
			Request:  &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: raw}}},
			Metadata: map[string]string{},
		}
	}

	// 1. Default redact action rewrites input and reports Outcome == "redacted".
	in := makeReqInput("hello SENSITIVE world")
	res := engine.RunPre(context.Background(), in, nil, policy.RequestPolicyNone)
	if res.Blocked || len(res.Triggered) != 1 {
		t.Fatalf("unexpected result: %+v", res)
	}
	if res.Triggered[0].Action != ActionRedact || res.Triggered[0].Outcome != "redacted" {
		t.Fatalf("triggered = %+v, want ActionRedact/redacted", res.Triggered[0])
	}
	if got := string(in.Request.Messages[0].Content); got != `"hello [REDACTED:secret-detection] world"` {
		t.Fatalf("content = %s, want redacted", got)
	}

	// 2. RequestPolicyLogOnly downgrades ActionRedact to ActionLog without mutating input.
	logIn := makeReqInput("hello SENSITIVE world")
	logRes := engine.RunPre(context.Background(), logIn, nil, policy.RequestPolicyLogOnly)
	if logRes.Blocked || len(logRes.Triggered) != 1 || logRes.Triggered[0].Action != ActionLog || logRes.Triggered[0].Outcome != "logged" {
		t.Fatalf("log-only result = %+v", logRes)
	}
	if got := string(logIn.Request.Messages[0].Content); got != `"hello SENSITIVE world"` {
		t.Fatalf("log-only mutated content to %s", got)
	}

	// 3. RequestPolicyStrict upgrades ActionRedact to ActionBlock without mutating input.
	strictIn := makeReqInput("hello SENSITIVE world")
	strictRes := engine.RunPre(context.Background(), strictIn, nil, policy.RequestPolicyStrict)
	if !strictRes.Blocked || len(strictRes.Triggered) != 1 || strictRes.Triggered[0].Action != ActionBlock || strictRes.Triggered[0].Outcome != "blocked" {
		t.Fatalf("strict result = %+v", strictRes)
	}
	if got := string(strictIn.Request.Messages[0].Content); got != `"hello SENSITIVE world"` {
		t.Fatalf("strict mutated content to %s", got)
	}

	// 4. Below-threshold match must not silently rewrite the request.
	highThresh := 0.95
	belowIn := makeReqInput("hello SENSITIVE world")
	belowRes := engine.RunPre(context.Background(), belowIn, &policy.Policy{
		Overrides: map[string]policy.Override{"secret-detection": {Threshold: &highThresh}},
	}, policy.RequestPolicyNone)
	if len(belowRes.Triggered) != 0 {
		t.Fatalf("below-threshold unexpectedly triggered: %+v", belowRes)
	}
	if got := string(belowIn.Request.Messages[0].Content); got != `"hello SENSITIVE world"` {
		t.Fatalf("below-threshold silently rewrote content to %s", got)
	}

	// 5. InspectionOnly projection must not be mutated and must report logged + passThroughNote.
	projIn := makeReqInput("hello SENSITIVE world")
	projIn.InspectionOnly = true
	projRes := engine.RunPre(context.Background(), projIn, nil, policy.RequestPolicyNone)
	if len(projRes.Triggered) != 1 || projRes.Triggered[0].Outcome != "logged" || !strings.Contains(projRes.Triggered[0].Message, passThroughNote) {
		t.Fatalf("inspection-only result = %+v", projRes)
	}
	if got := string(projIn.Request.Messages[0].Content); got != `"hello SENSITIVE world"` {
		t.Fatalf("inspection-only mutated projection to %s", got)
	}
}

func TestPlugin_OrgAndKeyPolicyActionRedactMetadataAndMonitor(t *testing.T) {
	for _, pipelineMode := range []string{"sequential", "parallel"} {
		t.Run("org/"+pipelineMode, func(t *testing.T) {
			g := &actionAwareRemediator{name: "secret-detection"}
			p := keyTestPlugin(&tenant.GuardrailConfig{
				PipelineMode: pipelineMode,
				Checks: map[string]*tenant.GuardrailCheck{
					"secret-detection": {Enabled: true, Action: "redact", ConfidenceThreshold: 0.5},
				},
			}, map[string]Guardrail{"secret-detection": g})

			rc := keyTestContext("key-a")
			defer rc.Release()
			rc.Request.Messages[0].Content = json.RawMessage(`"token SENSITIVE here"`)
			completeKeyTestContext(rc)

			res := p.ProcessRequest(context.Background(), rc)
			if res.Action != pipeline.Continue {
				t.Fatalf("org redact did not continue: %+v", res)
			}
			if got := string(rc.Request.Messages[0].Content); got != `"token [REDACTED:secret-detection] here"` {
				t.Fatalf("request content = %s", got)
			}
			if rc.Metadata["guardrail_action"] != "redacted" {
				t.Fatalf("guardrail_action = %q, want \"redacted\"", rc.Metadata["guardrail_action"])
			}
			if len(rc.GuardrailResults) != 1 || rc.GuardrailResults[0].Outcome != "redacted" || rc.GuardrailResults[0].Action != "redact" {
				t.Fatalf("results = %+v", rc.GuardrailResults)
			}
		})
	}

	t.Run("key-policy/monitor-would-redact", func(t *testing.T) {
		g := &actionAwareRemediator{name: "secret-detection"}
		pol := &tenant.KeyGuardrailPolicy{
			ID: "mon", Name: "Monitor Redact", Mode: "monitor", KeyIDs: []string{"key-a"},
			Checks: map[string]*tenant.GuardrailCheck{
				"secret-detection": {Enabled: true, Action: "redact", ConfidenceThreshold: 0.5},
			},
		}
		p := keyTestPlugin(&tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{pol}}, map[string]Guardrail{"secret-detection": g})

		rc := keyTestContext("key-a")
		defer rc.Release()
		rc.Request.Messages[0].Content = json.RawMessage(`"token SENSITIVE here"`)
		completeKeyTestContext(rc)

		res := p.ProcessRequest(context.Background(), rc)
		if res.Action != pipeline.Continue {
			t.Fatalf("monitor failed: %+v", res)
		}
		if got := string(rc.Request.Messages[0].Content); got != `"token SENSITIVE here"` {
			t.Fatalf("monitor mutated request: %s", got)
		}
		if len(rc.GuardrailResults) != 1 || rc.GuardrailResults[0].Outcome != "would_redact" || rc.GuardrailResults[0].WouldAction != "redact" || rc.GuardrailResults[0].Action != "log" {
			t.Fatalf("monitor attribution = %+v", rc.GuardrailResults)
		}
	})

	t.Run("metadata-rank-redacted-beats-warned-and-logged", func(t *testing.T) {
		if metadataActionRank("blocked") <= metadataActionRank("redacted") ||
			metadataActionRank("redacted") <= metadataActionRank("warned") ||
			metadataActionRank("warned") <= metadataActionRank("logged") {
			t.Fatalf("metadataActionRank violates blocked > redacted > warned > logged")
		}
	})

	t.Run("error-under-action-redact-is-logged-not-redacted", func(t *testing.T) {
		errCheck := &mockGuardrail{
			name:   "secret-detection",
			stage:  StagePre,
			result: &CheckResult{Err: errors.New("boom"), Pass: false, Score: 1, Message: "boom"},
		}
		p := keyTestPlugin(&tenant.GuardrailConfig{
			Checks: map[string]*tenant.GuardrailCheck{
				"secret-detection": {Enabled: true, Action: "redact"},
			},
		}, map[string]Guardrail{"secret-detection": errCheck})

		rc := keyTestContext("key-a")
		defer rc.Release()
		res := p.ProcessRequest(context.Background(), rc)
		if res.Action != pipeline.Continue {
			t.Fatalf("non-blocking redact error should continue: %+v", res)
		}
		if len(rc.GuardrailResults) != 1 || rc.GuardrailResults[0].Outcome != "logged" {
			t.Fatalf("errored redact result = %+v, want outcome logged", rc.GuardrailResults)
		}
	})
}

type asyncReadObserver struct {
	started chan struct{}
	release chan struct{}
	done    chan struct{}
	saw     string
	mu      sync.Mutex
}

func (a *asyncReadObserver) Name() string { return "async-read-observer" }
func (a *asyncReadObserver) Stage() Stage { return StagePre }
func (a *asyncReadObserver) Check(_ context.Context, input *CheckInput) *CheckResult {
	close(a.started)
	<-a.release
	var content string
	if input != nil && input.Request != nil && len(input.Request.Messages) > 0 {
		_ = json.Unmarshal(input.Request.Messages[0].Content, &content)
	}
	a.mu.Lock()
	a.saw = content
	a.mu.Unlock()
	close(a.done)
	return &CheckResult{Pass: true}
}

func TestEngine_RunAsyncClonesReadOnlyObserver(t *testing.T) {
	obs := &asyncReadObserver{
		started: make(chan struct{}),
		release: make(chan struct{}),
		done:    make(chan struct{}),
	}
	cfg := config.GuardrailsConfig{
		Enabled:        true,
		DefaultTimeout: 5 * time.Second,
		Rules: []config.GuardrailRuleConfig{{
			Name:   "async-read-observer",
			Stage:  "pre",
			Mode:   "async",
			Action: "log",
		}},
	}
	eng := NewEngine(cfg, map[string]Guardrail{"async-read-observer": obs})
	origRaw, _ := json.Marshal("original prompt")
	mutRaw, _ := json.Marshal("mutated after return")
	input := &CheckInput{
		Request: &models.ChatCompletionRequest{
			Model:    "gpt-4o",
			Messages: []models.Message{{Role: "user", Content: origRaw}},
		},
		Metadata: map[string]string{},
	}
	_ = eng.RunPre(context.Background(), input, nil, policy.RequestPolicyNone)
	<-obs.started
	// Simulate caller, subsequent sync remediator, or rc.Release mutating input concurrently.
	input.Request.Messages[0].Content = mutRaw
	input.Request.Messages = nil
	close(obs.release)
	<-obs.done
	obs.mu.Lock()
	saw := obs.saw
	obs.mu.Unlock()
	if saw != "original prompt" {
		t.Fatalf("async observer saw %q, want %q", saw, "original prompt")
	}
}
