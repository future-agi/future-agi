package guardrails

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

type stubPostGuardrail struct {
	name    string
	message string
	calls   int
}

func (g *stubPostGuardrail) Name() string { return g.name }
func (g *stubPostGuardrail) Stage() Stage { return StagePost }
func (g *stubPostGuardrail) Check(_ context.Context, _ *CheckInput) *CheckResult {
	g.calls++
	return &CheckResult{Pass: false, Score: 0.95, Message: g.message}
}

func TestStreamChecker_RecordsNonBlockingWarnLogMatchesOnce(t *testing.T) {
	warnRule := &stubPostGuardrail{name: "warn-rule", message: "soft warning"}
	logRule := &stubPostGuardrail{name: "log-rule", message: "audit match"}
	cfg := config.GuardrailsConfig{
		Enabled: true,
		Rules: []config.GuardrailRuleConfig{
			{Name: "warn-rule", Stage: "post", Mode: "sync", Action: "warn", Threshold: 0.5},
			{Name: "log-rule", Stage: "post", Mode: "sync", Action: "log", Threshold: 0.5},
		},
		Streaming: config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 5, FailureAction: "stop"},
	}
	eng := NewEngine(cfg, map[string]Guardrail{
		"warn-rule": warnRule,
		"log-rule":  logRule,
	})
	sc := NewStreamChecker(eng, cfg.Streaming, nil, policy.RequestPolicyNone, &models.ChatCompletionRequest{Model: "gpt-4o"}, nil)

	c1 := "hello "
	c2 := "world!"
	if res := sc.ProcessChunk(context.Background(), models.StreamChunk{
		Choices: []models.StreamChoice{{Index: 0, Delta: models.Delta{Content: &c1}}},
	}); res.Blocked {
		t.Fatalf("warn/log rules must not block chunk 1")
	}
	if res := sc.ProcessChunk(context.Background(), models.StreamChunk{
		Choices: []models.StreamChoice{{Index: 0, Delta: models.Delta{Content: &c2}}},
	}); res.Blocked {
		t.Fatalf("warn/log rules must not block chunk 2")
	}
	if res := sc.Finish(context.Background()); res.Blocked {
		t.Fatalf("warn/log rules must not block Finish")
	}

	rc := &models.RequestContext{Metadata: map[string]string{}}
	sc.StoreMatches(rc)
	// Calling StoreMatches again must stay idempotent (recorded once per rule/action).
	sc.StoreMatches(rc)

	if len(rc.GuardrailResults) != 2 {
		t.Fatalf("GuardrailResults len = %d, want 2: %+v", len(rc.GuardrailResults), rc.GuardrailResults)
	}
	if !rc.Flags.GuardrailTriggered {
		t.Error("expected GuardrailTriggered=true for recorded warn/log matches")
	}
}

func TestStreamChecker_BlockMessageUsesBlockingRuleNotEarlierWarnRule(t *testing.T) {
	warnRule := &stubPostGuardrail{name: "warn-first", message: "warn-only message"}
	blockRule := &stubPostGuardrail{name: "block-second", message: "blocking rule message"}
	cfg := config.GuardrailsConfig{
		Enabled: true,
		Rules: []config.GuardrailRuleConfig{
			{Name: "warn-first", Stage: "post", Mode: "sync", Action: "warn", Threshold: 0.5},
			{Name: "block-second", Stage: "post", Mode: "sync", Action: "block", Threshold: 0.5},
		},
		Streaming: config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 5, FailureAction: "stop"},
	}
	eng := NewEngine(cfg, map[string]Guardrail{
		"warn-first":   warnRule,
		"block-second": blockRule,
	})
	sc := NewStreamChecker(eng, cfg.Streaming, nil, policy.RequestPolicyNone, &models.ChatCompletionRequest{Model: "gpt-4o"}, nil)

	c := "hello world"
	res := sc.ProcessChunk(context.Background(), models.StreamChunk{
		Choices: []models.StreamChoice{{Index: 0, Delta: models.Delta{Content: &c}}},
	})
	if !res.Blocked {
		t.Fatal("expected stream to be blocked")
	}
	if res.Message != "blocking rule message" {
		t.Fatalf("block Message = %q, want %q", res.Message, "blocking rule message")
	}
}

func TestStreamChecker_DisclaimerModeRecordsMatchesAndDoesNotBlock(t *testing.T) {
	blockRule := &stubPostGuardrail{name: "block-rule", message: "disclaimer reason"}
	cfg := config.GuardrailsConfig{
		Enabled: true,
		Rules: []config.GuardrailRuleConfig{
			{Name: "block-rule", Stage: "post", Mode: "sync", Action: "block", Threshold: 0.5},
		},
		Streaming: config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 5, FailureAction: "disclaimer"},
	}
	eng := NewEngine(cfg, map[string]Guardrail{"block-rule": blockRule})
	sc := NewStreamChecker(eng, cfg.Streaming, nil, policy.RequestPolicyNone, &models.ChatCompletionRequest{Model: "gpt-4o"}, nil)

	c := "hello world"
	res := sc.ProcessChunk(context.Background(), models.StreamChunk{
		Choices: []models.StreamChoice{{Index: 0, Delta: models.Delta{Content: &c}}},
	})
	if res.Blocked {
		t.Fatal("disclaimer mode must not block")
	}
	if res.Disclaimer == "" {
		t.Fatal("expected disclaimer text in disclaimer mode")
	}

	rc := &models.RequestContext{Metadata: map[string]string{}}
	sc.StoreMatches(rc)
	if len(rc.GuardrailResults) != 1 || rc.GuardrailResults[0].Outcome != "disclaimer" {
		t.Fatalf("GuardrailResults = %+v, want 1 disclaimer entry", rc.GuardrailResults)
	}
}
