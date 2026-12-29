package guardrails_test

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	guardrails "github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func externalChunk(content string) models.StreamChunk {
	return models.StreamChunk{
		Choices: []models.StreamChoice{{Delta: models.Delta{Content: &content}}},
	}
}

func externalRedactChecker(t *testing.T, interval int, types ...string) *guardrails.StreamGuardrailChecker {
	t.Helper()
	selected := make([]interface{}, len(types))
	for i, typ := range types {
		selected[i] = typ
	}
	engine := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second,
		Rules: []config.GuardrailRuleConfig{{Name: "secret", Stage: "post", Mode: "sync", Action: "redact", Threshold: 0.5}}},
		map[string]guardrails.Guardrail{"secret": secrets.New(map[string]interface{}{"types": selected})})
	return guardrails.NewStreamChecker(engine, config.StreamingGuardrailConfig{Enabled: true, CheckInterval: interval, FailureAction: "redact"}, nil, policy.RequestPolicyNone, &models.ChatCompletionRequest{Model: "gpt-4o"}, nil)
}

func flushedText(chunks []models.StreamChunk) string {
	var b strings.Builder
	for _, chunk := range chunks {
		for _, choice := range chunk.Choices {
			if choice.Delta.Content != nil {
				b.WriteString(*choice.Delta.Content)
			}
		}
	}
	return b.String()
}

func TestStreamChecker_RedactsAcrossChunksAndFlushesEOF(t *testing.T) {
	sc := externalRedactChecker(t, 1, "openai_key")
	first := sc.ProcessChunk(context.Background(), externalChunk("prefix sk-"))
	if len(first.Chunks) != 0 {
		t.Fatal("the first chunk must remain held")
	}
	second := sc.ProcessChunk(context.Background(), externalChunk("proj-"+strings.Repeat("Synthetic9", 3)+" suffix"))
	if second.Blocked || len(second.Chunks) != 0 {
		t.Fatal("redact mode must hold all text until EOF")
	}
	if result := sc.Finish(context.Background()); result.Blocked {
		t.Fatalf("Finish blocked: %s", result.Message)
	}
	got := flushedText(sc.Flush())
	if strings.Contains(got, "sk-proj-") || strings.Contains(got, "Synthetic9") {
		t.Fatalf("raw secret survived: %q", got)
	}
	if !strings.Contains(got, "prefix ") || !strings.Contains(got, " suffix") {
		t.Fatalf("safe text lost: %q", got)
	}
}

func TestStreamChecker_CumulatesPIIAndSecretRedactions(t *testing.T) {
	token := "sk-proj-" + strings.Repeat("Synthetic9", 3)
	engine := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second,
		Rules: []config.GuardrailRuleConfig{
			{Name: "pii-detection", Stage: "post", Mode: "sync", Action: "redact", Threshold: 0.5},
			{Name: "secret-detection", Stage: "post", Mode: "sync", Action: "redact", Threshold: 0.5},
		}}, map[string]guardrails.Guardrail{
		"pii-detection":    pii.New(map[string]interface{}{"entities": []interface{}{"ssn"}}),
		"secret-detection": secrets.New(map[string]interface{}{"types": []interface{}{"openai_key"}}),
	})
	sc := guardrails.NewStreamChecker(engine, config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 1, FailureAction: "redact"}, nil, policy.RequestPolicyNone, &models.ChatCompletionRequest{Model: "gpt-4o"}, nil)
	sc.ProcessChunk(context.Background(), externalChunk("SSN 123-45-6789 and token "+token))
	if result := sc.Finish(context.Background()); result.Blocked {
		t.Fatalf("Finish blocked: %s", result.Message)
	}
	got := flushedText(sc.Flush())
	if strings.Contains(got, "123-45-6789") || strings.Contains(got, token) ||
		!strings.Contains(got, "[REDACTED:ssn]") || !strings.Contains(got, "[REDACTED:openai_key]") {
		t.Fatalf("cumulative redaction lost a match: %q", got)
	}
}

type failingStreamMask struct{}

func (failingStreamMask) Name() string            { return "failing-stream-mask" }
func (failingStreamMask) Stage() guardrails.Stage { return guardrails.StagePost }
func (failingStreamMask) MutatesInput() bool      { return true }
func (failingStreamMask) Check(context.Context, *guardrails.CheckInput) *guardrails.CheckResult {
	return guardrails.ExecutionFailure("mask unavailable")
}

func TestStreamChecker_RedactFailsClosedForFailedOwnMask(t *testing.T) {
	for _, action := range []string{"log", "warn"} {
		t.Run(action, func(t *testing.T) {
			engine := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second,
				Rules: []config.GuardrailRuleConfig{{Name: "failing-stream-mask", Stage: "post", Mode: "sync", Action: action, Threshold: 0.5}}},
				map[string]guardrails.Guardrail{"failing-stream-mask": failingStreamMask{}})
			sc := guardrails.NewStreamChecker(engine, config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 1, FailureAction: "redact"}, nil, policy.RequestPolicyNone, &models.ChatCompletionRequest{Model: "gpt-4o"}, nil)
			result := sc.ProcessChunk(context.Background(), externalChunk("answer"))
			if !result.Blocked {
				t.Fatalf("failed response mask emitted a stream: %+v", result)
			}
		})
	}
}

func TestStreamChecker_JWTLongerThan256AcrossChunks(t *testing.T) {
	token := "eyJ" + strings.Repeat("A", 130) + "." + strings.Repeat("B", 130) + "." + strings.Repeat("C", 130)
	sc := externalRedactChecker(t, 1, "jwt")
	sc.ProcessChunk(context.Background(), externalChunk("prefix "+token[:180]))
	sc.ProcessChunk(context.Background(), externalChunk(token[180:]+" after"))
	if result := sc.Finish(context.Background()); result.Blocked {
		t.Fatalf("Finish blocked: %s", result.Message)
	}
	got := flushedText(sc.Flush())
	if strings.Contains(got, token) || strings.Contains(got, "eyJ") {
		t.Fatalf("JWT survived: %q", got)
	}
	if !strings.Contains(got, "prefix ") || !strings.Contains(got, " after") {
		t.Fatalf("safe text lost: %q", got)
	}
}

func TestStreamChecker_CheckIntervalOver256DoesNotReleaseUncheckedText(t *testing.T) {
	token := "sk-proj-" + strings.Repeat("Synthetic9", 3)
	sc := externalRedactChecker(t, 512, "openai_key")
	first := sc.ProcessChunk(context.Background(), externalChunk(strings.Repeat("safe ", 60)))
	if strings.Contains(flushedText(first.Chunks), "safe") {
		t.Fatal("unchecked text was released")
	}
	sc.ProcessChunk(context.Background(), externalChunk(token+" tail"))
	if result := sc.Finish(context.Background()); result.Blocked {
		t.Fatalf("Finish blocked: %s", result.Message)
	}
	got := flushedText(sc.Flush())
	if strings.Contains(got, token) || !strings.Contains(got, " tail") {
		t.Fatalf("bad final text: %q", got)
	}
}

func TestStreamChecker_BlockInRedactModeNeverFlushesRawTail(t *testing.T) {
	engine := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second,
		Rules: []config.GuardrailRuleConfig{{Name: "blocker", Stage: "post", Mode: "sync", Action: "block", Threshold: 0.5}}},
		map[string]guardrails.Guardrail{"blocker": blockExternalGuardrail{}})
	sc := guardrails.NewStreamChecker(engine, config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 1, FailureAction: "redact"}, nil, policy.RequestPolicyNone, &models.ChatCompletionRequest{Model: "gpt-4o"}, nil)
	sc.ProcessChunk(context.Background(), externalChunk("raw tail that must not escape"))
	result := sc.Finish(context.Background())
	if !result.Blocked {
		t.Fatal("expected block")
	}
	if got := flushedText(sc.Flush()); got != "" {
		t.Fatalf("blocked stream flushed raw text: %q", got)
	}
}

type blockExternalGuardrail struct{}

func (blockExternalGuardrail) Name() string { return "blocker" }

func (blockExternalGuardrail) Stage() guardrails.Stage { return guardrails.StagePost }

func (blockExternalGuardrail) Check(context.Context, *guardrails.CheckInput) *guardrails.CheckResult {
	return &guardrails.CheckResult{Pass: false, Score: 1, Message: "blocked"}
}

func TestStreamChecker_TextAndFinishMetadataArePreservedWhileHeld(t *testing.T) {
	sc := externalRedactChecker(t, 512, "openai_key")
	text := "held text"
	reason := "stop"
	role := "assistant"
	chunk := models.StreamChunk{ID: "id", Model: "model", Choices: []models.StreamChoice{{Index: 0, Delta: models.Delta{Role: role, Content: &text}, FinishReason: &reason}}}
	result := sc.ProcessChunk(context.Background(), chunk)
	if len(result.Chunks) == 0 || result.Chunks[0].Choices[0].Delta.Role != role {
		t.Fatal("metadata was dropped")
	}
	if result.Chunks[0].Choices[0].Delta.Content != nil {
		t.Fatal("raw text escaped")
	}
	if result.Chunks[0].Choices[0].FinishReason != nil {
		t.Fatal("finish metadata escaped prior to flush")
	}
}

func TestStreamChecker_FlushesTextAheadOfFinishMetadata(t *testing.T) {
	sc := externalRedactChecker(t, 512, "openai_key")
	text := "safe text"
	reason := "stop"
	result := sc.ProcessChunk(context.Background(), models.StreamChunk{
		Choices: []models.StreamChoice{{Delta: models.Delta{Content: &text}, FinishReason: &reason}},
	})
	if len(result.Chunks) != 0 {
		t.Fatal("text and finish metadata must remain held")
	}
	if result := sc.Finish(context.Background()); result.Blocked {
		t.Fatalf("Finish blocked: %s", result.Message)
	}
	flushed := sc.Flush()
	if len(flushed) < 2 || flushed[0].Choices[0].Delta.Content == nil || flushed[len(flushed)-1].Choices[0].FinishReason == nil {
		t.Fatalf("flush order did not put text ahead of finish metadata: %+v", flushed)
	}
}

func TestSecretsResponseToolCallArgumentsAreRedacted(t *testing.T) {
	token := "sk-proj-" + strings.Repeat("Synthetic9", 3)
	response := &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{ToolCalls: []models.ToolCall{{Function: models.FunctionCall{Name: "lookup", Arguments: `{"token":"` + token + `"}`}}}}}}}
	secret := secrets.New(map[string]interface{}{"types": []interface{}{"openai_key"}})
	input := &guardrails.CheckInput{Response: response, Action: guardrails.ActionRedact, RewriteResponse: true}
	result := secret.Check(context.Background(), input)
	if result.Pass || strings.Contains(response.Choices[0].Message.ToolCalls[0].Function.Arguments, token) {
		t.Fatalf("tool call secret survived: %+v", response)
	}
}

func TestPIIResponseToolCallArgumentsAreRedacted(t *testing.T) {
	response := &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{ToolCalls: []models.ToolCall{{Function: models.FunctionCall{Name: "lookup", Arguments: `{"email":"person@example.com"}`}}}}}}}
	check := pii.New(map[string]interface{}{"entities": []interface{}{"email"}})
	result := check.Check(context.Background(), &guardrails.CheckInput{Response: response, Action: guardrails.ActionRedact, RewriteResponse: true})
	if result.Pass || strings.Contains(response.Choices[0].Message.ToolCalls[0].Function.Arguments, "person@example.com") {
		t.Fatalf("PII in tool call survived: %+v", response)
	}
}

func TestStreamChecker_ToolCallArgumentsAreRedacted(t *testing.T) {
	token := "sk-proj-" + strings.Repeat("Synthetic9", 3)
	part := func(arguments string) models.StreamChunk {
		return models.StreamChunk{Choices: []models.StreamChoice{{Index: 0, Delta: models.Delta{ToolCalls: []models.ToolCallDelta{{Index: 0, ID: "call_1", Type: "function", Function: &models.FunctionCallDelta{Name: "lookup", Arguments: arguments}}}}}}}
	}
	sc := externalRedactChecker(t, 1, "openai_key")
	sc.ProcessChunk(context.Background(), part(`{"token":"`+token[:12]))
	sc.ProcessChunk(context.Background(), part(token[12:]+`"}`))
	if result := sc.Finish(context.Background()); result.Blocked {
		t.Fatalf("Finish blocked: %s", result.Message)
	}
	var args string
	for _, chunk := range sc.Flush() {
		for _, choice := range chunk.Choices {
			for _, call := range choice.Delta.ToolCalls {
				if call.Function != nil {
					args += call.Function.Arguments
				}
			}
		}
	}
	if strings.Contains(args, token) || strings.Contains(args, "Synthetic9") {
		t.Fatalf("tool-call secret survived: %q", args)
	}
}

// The input of a custom tool's call is free text, not JSON: a secret in it is
// rewritten as in any text, and the call goes on as a custom one.
func TestStreamChecker_CustomToolCallInputIsRedacted(t *testing.T) {
	token := "sk-proj-" + strings.Repeat("Synthetic9", 3)
	part := func(call models.ToolCallDelta) models.StreamChunk {
		return models.StreamChunk{Choices: []models.StreamChoice{{Index: 0, Delta: models.Delta{ToolCalls: []models.ToolCallDelta{call}}}}}
	}
	sc := externalRedactChecker(t, 1, "openai_key")
	sc.ProcessChunk(context.Background(), part(models.ToolCallDelta{ID: "call_1", Type: models.ToolTypeCustom, Custom: true, Function: &models.FunctionCallDelta{Name: "run_code", Arguments: "print('" + token[:12]}}))
	sc.ProcessChunk(context.Background(), part(models.ToolCallDelta{Custom: true, Function: &models.FunctionCallDelta{Arguments: token[12:] + "')"}}))
	if result := sc.Finish(context.Background()); result.Blocked {
		t.Fatalf("Finish blocked: %s", result.Message)
	}
	var calls []models.ToolCallDelta
	for _, chunk := range sc.Flush() {
		for _, choice := range chunk.Choices {
			calls = append(calls, choice.Delta.ToolCalls...)
		}
	}
	if len(calls) != 1 || calls[0].Function == nil {
		t.Fatalf("flushed calls = %+v, want one with its input", calls)
	}
	call := calls[0]
	if !call.Custom || call.Type != models.ToolTypeCustom || call.ID != "call_1" || call.Function.Name != "run_code" {
		t.Fatalf("the call is not the custom one that was sent: %+v", call)
	}
	if got, want := call.Function.Arguments, "print('[REDACTED:openai_key]')"; got != want {
		t.Fatalf("input = %q, want %q", got, want)
	}
}

type failingStreamObserver struct{}

func (failingStreamObserver) Name() string            { return "failing-stream-observer" }
func (failingStreamObserver) Stage() guardrails.Stage { return guardrails.StagePost }
func (failingStreamObserver) MutatesInput() bool      { return false }
func (failingStreamObserver) Check(context.Context, *guardrails.CheckInput) *guardrails.CheckResult {
	return guardrails.ExecutionFailure("observer unavailable")
}

func TestStreamChecker_RedactDoesNotBlockFailedLogOrWarnObserver(t *testing.T) {
	for _, action := range []string{"log", "warn"} {
		t.Run(action, func(t *testing.T) {
			engine := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second,
				Rules: []config.GuardrailRuleConfig{{Name: "failing-stream-observer", Stage: "post", Mode: "sync", Action: action, Threshold: 0.5}}},
				map[string]guardrails.Guardrail{"failing-stream-observer": failingStreamObserver{}})
			sc := guardrails.NewStreamChecker(engine, config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 1, FailureAction: "redact"}, nil, policy.RequestPolicyNone, &models.ChatCompletionRequest{Model: "gpt-4o"}, nil)
			if result := sc.ProcessChunk(context.Background(), externalChunk("answer")); result.Blocked {
				t.Fatalf("failed non-mutating %s rule blocked redact stream: %+v", action, result)
			}
		})
	}
}
