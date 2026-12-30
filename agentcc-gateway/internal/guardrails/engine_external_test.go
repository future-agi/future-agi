package guardrails_test

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	guardrails "github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/blocklist"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestEngine_PostActionRedactRewritesResponse(t *testing.T) {
	token := "sk-proj-" + strings.Repeat("Synthetic9", 3)
	content, _ := json.Marshal("model echoed " + token)
	response := &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{Content: content}}}}
	engine := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second,
		Rules: []config.GuardrailRuleConfig{{Name: "secret-detection", Stage: "post", Mode: "sync", Action: "redact", Threshold: 0.5}}},
		map[string]guardrails.Guardrail{"secret-detection": secrets.New(map[string]interface{}{"types": []interface{}{"openai_key"}})})
	result := engine.RunPost(context.Background(), &guardrails.CheckInput{Response: response}, nil, policy.RequestPolicyNone)
	if result.Blocked {
		t.Fatalf("redaction blocked the response: %+v", result)
	}
	got := string(response.Choices[0].Message.Content)
	if strings.Contains(got, token) {
		t.Fatalf("response retained sensitive value: %s", got)
	}
	if !strings.Contains(got, "[REDACTED:openai_key]") {
		t.Fatalf("response was not redacted: %s", got)
	}
}

func TestPlugin_ProcessResponseRedactsNonStreamAnswer(t *testing.T) {
	token := "sk-proj-" + strings.Repeat("Synthetic9", 3)
	content, _ := json.Marshal("model echoed " + token)
	engine := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second,
		Rules: []config.GuardrailRuleConfig{{Name: "secret-detection", Stage: "post", Mode: "sync", Action: "redact", Threshold: 0.5}}},
		map[string]guardrails.Guardrail{"secret-detection": secrets.New(map[string]interface{}{"types": []interface{}{"openai_key"}})})
	plugin := guardrails.NewPlugin(engine, nil, nil, nil, nil)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Request = &models.ChatCompletionRequest{Model: "gpt-4o"}
	rc.Response = &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{Content: content}}}}
	result := plugin.ProcessResponse(context.Background(), rc)
	if result.Error != nil {
		t.Fatalf("response processing failed: %v", result.Error)
	}
	got := string(rc.Response.Choices[0].Message.Content)
	if strings.Contains(got, token) || !strings.Contains(got, "[REDACTED:openai_key]") {
		t.Fatalf("non-stream response was not redacted: %s", got)
	}
}

type projectionMasker struct{}

func (projectionMasker) Name() string            { return "projection-masker" }
func (projectionMasker) Stage() guardrails.Stage { return guardrails.StagePost }
func (projectionMasker) MutatesInput() bool      { return true }
func (projectionMasker) Check(_ context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if input != nil && input.Response != nil {
		input.Response.Choices[0].Message.Content = json.RawMessage(`"[MASKED]"`)
		input.Response.Choices[0].Logprobs = nil
	}
	return &guardrails.CheckResult{Pass: false, Score: 1, Message: "masked"}
}

type rawProjectionBlocker struct{ seen string }

func (g *rawProjectionBlocker) Name() string            { return "raw-projection-blocker" }
func (g *rawProjectionBlocker) Stage() guardrails.Stage { return guardrails.StagePost }
func (g *rawProjectionBlocker) Check(_ context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	g.seen = string(input.Response.Choices[0].Message.Content)
	return &guardrails.CheckResult{Pass: false, Score: 1, Message: "raw answer blocked"}
}

func TestEngine_InspectionOnlyLaterCheckReadsRawAnswer(t *testing.T) {
	blocker := &rawProjectionBlocker{}
	engine := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second,
		Rules: []config.GuardrailRuleConfig{
			{Name: "projection-masker", Stage: "post", Mode: "sync", Action: "redact", Threshold: 0.5},
			{Name: "raw-projection-blocker", Stage: "post", Mode: "sync", Action: "block", Threshold: 0.5},
		}}, map[string]guardrails.Guardrail{
		"projection-masker": projectionMasker{}, "raw-projection-blocker": blocker,
	})
	response := &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{Content: json.RawMessage("\"DROP " + "TABLE users\"")}}}}
	result := engine.RunPost(context.Background(), &guardrails.CheckInput{Response: response, InspectionOnly: true}, nil, policy.RequestPolicyNone)
	if !result.Blocked || blocker.seen != "\"DROP "+"TABLE users\"" {
		t.Fatalf("later check saw %q, result=%+v", blocker.seen, result)
	}
	if got := string(response.Choices[0].Message.Content); got != `"[MASKED]"` {
		t.Fatalf("masked projection was not retained: %s", got)
	}
}

func TestEngine_InspectionOnlyRedactionClearsLogprobs(t *testing.T) {
	logprobs := json.RawMessage(`{"content": [{"token": "sensitive"}]}`)
	response := &models.ChatCompletionResponse{Choices: []models.Choice{{
		Message:  models.Message{Content: json.RawMessage("\"DROP " + "TABLE users\"")},
		Logprobs: &logprobs,
	}}}
	engine := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second,
		Rules: []config.GuardrailRuleConfig{{Name: "projection-masker", Stage: "post", Mode: "sync", Action: "redact", Threshold: 0.5}}},
		map[string]guardrails.Guardrail{"projection-masker": projectionMasker{}})
	result := engine.RunPost(context.Background(), &guardrails.CheckInput{Response: response, InspectionOnly: true}, nil, policy.RequestPolicyNone)
	if result.Blocked {
		t.Fatalf("redaction blocked the response: %+v", result)
	}
	if response.Choices[0].Logprobs != nil {
		t.Fatalf("redaction retained logprobs: %v", response.Choices[0].Logprobs)
	}
}

func TestPlugin_ProcessResponsePIIRedactionClearsRefusalLogprobs(t *testing.T) {
	logprobs := json.RawMessage(`{"content": [{"token": "sensitive"}]}`)
	refusal := "SSN 123-45-6789"
	engine := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second,
		Rules: []config.GuardrailRuleConfig{{Name: "pii-detection", Stage: "post", Mode: "sync", Action: "redact", Threshold: 0.5}}},
		map[string]guardrails.Guardrail{"pii-detection": pii.New(nil)})
	plugin := guardrails.NewPlugin(engine, nil, nil, nil, nil)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Request = &models.ChatCompletionRequest{Model: "gpt-4o"}
	rc.Response = &models.ChatCompletionResponse{Choices: []models.Choice{{
		Message:  models.Message{Role: "assistant", Content: json.RawMessage(`null`), Refusal: &refusal},
		Logprobs: &logprobs,
	}}}
	result := plugin.ProcessResponse(context.Background(), rc)
	if result.Error != nil {
		t.Fatalf("response processing failed: %v", result.Error)
	}
	got := rc.Response.Choices[0]
	if got.Message.Refusal == nil || *got.Message.Refusal != "SSN [REDACTED:ssn]" {
		t.Fatalf("refusal was not redacted: %v", got.Message.Refusal)
	}
	if got.Logprobs != nil {
		t.Fatalf("PII refusal redaction retained logprobs: %v", got.Logprobs)
	}
}

func TestResponseRedactionClearsLogprobs(t *testing.T) {
	tests := []struct {
		name  string
		check guardrails.Guardrail
		text  string
	}{
		{"secrets", secrets.New(map[string]interface{}{"types": []interface{}{"openai_key"}}), "sk-proj-" + strings.Repeat("Synthetic9", 3)},
		{"blocklist", blocklist.New(map[string]interface{}{"words": []interface{}{"forbidden"}}), "forbidden value"},
		{"pii", pii.New(map[string]interface{}{"entities": []interface{}{"ssn"}}), "SSN 123-45-6789"},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			logprobs := json.RawMessage(`{"content": [{"token": "sensitive"}]}`)
			input := &guardrails.CheckInput{
				Action: guardrails.ActionRedact, RewriteResponse: true,
				Response: &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: mustJSON(tc.text)}, Logprobs: &logprobs}}},
			}
			result := tc.check.Check(context.Background(), input)
			if result.Pass || input.Response.Choices[0].Logprobs != nil {
				t.Fatalf("redaction result=%+v logprobs=%v", result, input.Response.Choices[0].Logprobs)
			}
		})
	}
}

func mustJSON(value string) json.RawMessage {
	encoded, _ := json.Marshal(value)
	return encoded
}
