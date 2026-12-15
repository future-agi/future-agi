package guardrails

import (
	"context"
	"encoding/json"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A check's input copy costs per message, not per byte of prompt (review on
// PR 334, item 4): a 4 MB prompt through 5 sync checks allocates kilobytes,
// not a copy of the prompt per check.
func TestSyncChecksDoNotCopyPromptBytes(t *testing.T) {
	registry := map[string]Guardrail{}
	var rules []config.GuardrailRuleConfig
	for _, name := range []string{"a", "b", "c", "d", "e"} {
		registry[name] = passCheck{name: name}
		rules = append(rules, config.GuardrailRuleConfig{Name: name, Stage: "pre", Mode: "sync", Action: "block"})
	}
	engine := NewEngine(config.GuardrailsConfig{DefaultTimeout: 30 * time.Second, Rules: rules}, registry)
	content, _ := json.Marshal(strings.Repeat("x", 4<<20))
	input := &CheckInput{Request: &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: content}}}}

	var before, after runtime.MemStats
	runtime.GC()
	runtime.ReadMemStats(&before)
	if r := engine.RunPre(context.Background(), input, nil, policy.RequestPolicyNone); r.Blocked {
		t.Fatal("pass checks blocked")
	}
	runtime.ReadMemStats(&after)
	if allocated := after.TotalAlloc - before.TotalAlloc; allocated > 1<<20 {
		t.Fatalf("5 checks on a 4 MB prompt allocated %d bytes; the prompt is being copied", allocated)
	}
}

// A check that outlives its timeout keeps writing only its own copy: the
// request's messages, their tool calls and the answer's choices are not
// touched, and the request fails as a timed-out check does.
func TestTimedOutCheckWritesOnlyItsOwnCopy(t *testing.T) {
	engine := NewEngine(config.GuardrailsConfig{}, nil)
	started, release, done := make(chan struct{}), make(chan struct{}), make(chan struct{})
	rule := resolvedRule{timeout: 20 * time.Millisecond, action: ActionBlock, guardrail: &callbackGuardrail{name: "slow", check: func(in *CheckInput) *CheckResult {
		close(started)
		<-release
		in.Request.Model = "rewritten"
		in.Request.Messages[0].Content = json.RawMessage(`"rewritten"`)
		in.Request.Messages[0].ToolCalls[0].ID = "rewritten"
		in.Response.Choices[0].Message.Content = json.RawMessage(`"rewritten"`)
		in.Response.Usage.TotalTokens = 999
		in.Metadata["k"] = "rewritten"
		close(done)
		return &CheckResult{Pass: true}
	}}}
	input := &CheckInput{
		Request: &models.ChatCompletionRequest{Model: "m", Messages: []models.Message{{
			Role: "user", Content: json.RawMessage(`"hi"`), ToolCalls: []models.ToolCall{{ID: "call"}},
		}}},
		Response: &models.ChatCompletionResponse{
			Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)}}},
			Usage:   &models.Usage{TotalTokens: 3},
		},
		Metadata: map[string]string{"k": "v"},
	}
	cr := engine.runSync(context.Background(), rule, input)
	<-started
	close(release)
	<-done
	if cr == nil || cr.Pass || !cr.OperationalError {
		t.Fatalf("timed-out check = %+v, want an operational failure", cr)
	}
	req, resp := input.Request, input.Response
	if req.Model != "m" || string(req.Messages[0].Content) != `"hi"` || req.Messages[0].ToolCalls[0].ID != "call" ||
		string(resp.Choices[0].Message.Content) != `"ok"` || resp.Usage.TotalTokens != 3 || input.Metadata["k"] != "v" {
		t.Fatalf("timed-out check wrote the shared input: %+v %+v %v", req, resp, input.Metadata)
	}
}

// A check that returns in time has its rewrite applied, as before.
func TestReturnedCheckRewriteIsApplied(t *testing.T) {
	engine := NewEngine(config.GuardrailsConfig{}, nil)
	rule := resolvedRule{timeout: time.Second, action: ActionBlock, guardrail: &callbackGuardrail{name: "mask", check: func(in *CheckInput) *CheckResult {
		in.Request.Messages[0].Content = json.RawMessage(`"[masked]"`)
		return &CheckResult{Pass: true}
	}}}
	input := &CheckInput{Request: &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"secret"`)}}}}
	if cr := engine.runSync(context.Background(), rule, input); cr == nil || !cr.Pass {
		t.Fatalf("check = %+v", cr)
	}
	if got := string(input.Request.Messages[0].Content); got != `"[masked]"` {
		t.Fatalf("rewrite not applied: %s", got)
	}
}
