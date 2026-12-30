package openai

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestGroqThinking_Qwen3NormalizesEffortAndParsedFormat(t *testing.T) {
	p, err := New("groq", config.ProviderConfig{BaseURL: "https://api.groq.com/openai/v1", Type: "groq", APIKey: "k"})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	t.Cleanup(func() { _ = p.Close() })

	req := &models.ChatCompletionRequest{
		Model:    "qwen/qwen3-32b",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"solve"`)}},
		Extra: map[string]json.RawMessage{
			"thinking":          json.RawMessage(`{"type":"enabled","budget_tokens":4096}`),
			"include_reasoning": json.RawMessage(`true`),
		},
	}

	out := p.prepareChatRequest(req, false)
	if _, hasThinking := out.Extra["thinking"]; hasThinking {
		t.Fatalf("expected thinking to be stripped for Groq, got %s", out.Extra["thinking"])
	}
	if _, hasInclude := out.Extra["include_reasoning"]; hasInclude {
		t.Fatalf("expected include_reasoning to be stripped for Qwen3")
	}
	if got := string(out.Extra["reasoning_effort"]); got != `"default"` {
		t.Fatalf("reasoning_effort = %s, want \"default\"", got)
	}
	if got := string(out.Extra["reasoning_format"]); got != `"parsed"` {
		t.Fatalf("reasoning_format = %s, want \"parsed\"", got)
	}
	// Caller's original Extra map must not be mutated.
	if _, ok := req.Extra["thinking"]; !ok {
		t.Fatalf("caller req.Extra was mutated")
	}
}

func TestGroqThinking_GPTOSSStripsFormatAndUsesIncludeReasoning(t *testing.T) {
	p, err := New("groq", config.ProviderConfig{BaseURL: "https://api.groq.com/openai/v1", Type: "groq", APIKey: "k"})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	t.Cleanup(func() { _ = p.Close() })

	req := &models.ChatCompletionRequest{
		Model:    "openai/gpt-oss-120b",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"solve"`)}},
		Extra: map[string]json.RawMessage{
			"reasoning_effort": json.RawMessage(`"minimal"`),
			"reasoning_format": json.RawMessage(`"parsed"`),
		},
	}

	out := p.prepareChatRequest(req, false)
	if _, hasFormat := out.Extra["reasoning_format"]; hasFormat {
		t.Fatalf("expected reasoning_format stripped for GPT-OSS")
	}
	if got := string(out.Extra["reasoning_effort"]); got != `"low"` {
		t.Fatalf("reasoning_effort = %s, want \"low\"", got)
	}
	if got := string(out.Extra["include_reasoning"]); got != `true` {
		t.Fatalf("include_reasoning = %s, want true", got)
	}
}

func TestGroqThinking_DeepSeekR1StripsEffort(t *testing.T) {
	p, err := New("groq", config.ProviderConfig{BaseURL: "https://api.groq.com/openai/v1", Type: "groq", APIKey: "k"})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	t.Cleanup(func() { _ = p.Close() })

	req := &models.ChatCompletionRequest{
		Model:    "deepseek-r1-distill-llama-70b",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"solve"`)}},
		Extra: map[string]json.RawMessage{
			"reasoning_effort":  json.RawMessage(`"high"`),
			"include_reasoning": json.RawMessage(`true`),
		},
	}

	out := p.prepareChatRequest(req, false)
	if _, hasEffort := out.Extra["reasoning_effort"]; hasEffort {
		t.Fatalf("expected reasoning_effort stripped for DeepSeek-R1")
	}
	if _, hasInclude := out.Extra["include_reasoning"]; hasInclude {
		t.Fatalf("expected include_reasoning stripped for DeepSeek-R1")
	}
	if got := string(out.Extra["reasoning_format"]); got != `"parsed"` {
		t.Fatalf("reasoning_format = %s, want \"parsed\"", got)
	}
}

func TestGroqStream_DeltaReasoningMarksSawOutputAndMirrorsReasoningContent(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		// Emit a Groq reasoning delta and then cut off without finish_reason or [DONE].
		_, _ = io.WriteString(w, "data: {\"id\":\"chatcmpl-1\",\"object\":\"chat.completion.chunk\",\"model\":\"qwen/qwen3-32b\",\"choices\":[{\"index\":0,\"delta\":{\"reasoning\":\"step 1\"}}]}\n\n")
	}))
	t.Cleanup(srv.Close)

	p, err := New("groq", config.ProviderConfig{BaseURL: srv.URL, Type: "groq", APIKey: "k"})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	t.Cleanup(func() { _ = p.Close() })

	chunks, errs := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "qwen/qwen3-32b",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		Stream:   true,
	})

	var gotReasoning string
	for c := range chunks {
		if len(c.Choices) > 0 && c.Choices[0].Delta.ReasoningContent != nil {
			gotReasoning += *c.Choices[0].Delta.ReasoningContent
		}
	}
	var streamErr error
	for e := range errs {
		streamErr = e
	}
	if gotReasoning != "step 1" {
		t.Fatalf("mirrored ReasoningContent = %q, want %q", gotReasoning, "step 1")
	}
	// Because Delta.Reasoning marked sawOutput=true, clean EOF without finish_reason must fail 502.
	var apiErr *models.APIError
	if !errors.As(streamErr, &apiErr) || apiErr.Status != http.StatusBadGateway {
		t.Fatalf("expected 502 on truncated reasoning-only stream, got %v", streamErr)
	}
}

func TestOpenAI_NonJSON429FallsBackToGatewayError(t *testing.T) {
	hdr := http.Header{"Retry-After": []string{"7"}}
	apiErr := parseProviderErrorWithHeaders(http.StatusTooManyRequests, hdr, []byte("<html>429 Too Many Requests</html>"))
	if apiErr == nil {
		t.Fatal("expected APIError")
	}
	if apiErr.Status != http.StatusBadGateway {
		t.Fatalf("Status = %d, want 502", apiErr.Status)
	}
	if apiErr.Type != models.ErrTypeUpstream {
		t.Fatalf("Type = %q, want %q", apiErr.Type, models.ErrTypeUpstream)
	}
	if apiErr.RetryAfter != "7" {
		t.Fatalf("RetryAfter = %q, want \"7\"", apiErr.RetryAfter)
	}
}

func TestOpenAI_DirectPrefixStrippingOnOfficialHost(t *testing.T) {
	p, err := New("openai", config.ProviderConfig{BaseURL: "https://api.openai.com/v1", APIKey: "k"})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	t.Cleanup(func() { _ = p.Close() })

	out := p.prepareChatRequest(&models.ChatCompletionRequest{
		Model:    "openai/gpt-4o-mini",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	}, false)
	if out.Model != "gpt-4o-mini" {
		t.Fatalf("Model = %q, want %q", out.Model, "gpt-4o-mini")
	}
}

func TestResponsesToChat_ExtractsReasoningSummary(t *testing.T) {
	raw := `{
		"id": "resp_1",
		"model": "gpt-5.6",
		"status": "completed",
		"output": [
			{"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "Checked the inputs."}]},
			{"type": "message", "id": "msg_1", "content": [{"type": "output_text", "text": "42"}]}
		]
	}`
	var rr responsesResponse
	if err := json.Unmarshal([]byte(raw), &rr); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	chatResp, err := rr.toChat()
	if err != nil {
		t.Fatalf("toChat: %v", err)
	}
	if len(chatResp.Choices) != 1 {
		t.Fatalf("choices = %d, want 1", len(chatResp.Choices))
	}
	if got := chatResp.Choices[0].Message.ReasoningContent; got != "Checked the inputs." {
		t.Fatalf("ReasoningContent = %q, want %q", got, "Checked the inputs.")
	}
	if got := strings.Trim(string(chatResp.Choices[0].Message.Content), `"`); got != "42" {
		t.Fatalf("Content = %q, want 42", got)
	}
}

func TestGroqPrepareChatRequestStripsAssistantReasoningContentWithoutMutatingCaller(t *testing.T) {
	p, err := New("groq", config.ProviderConfig{BaseURL: "https://api.groq.com/openai/v1", Type: "groq", APIKey: "k"})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	t.Cleanup(func() { _ = p.Close() })
	req := &models.ChatCompletionRequest{
		Model: "qwen/qwen3-32b",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"hi"`)},
			{Role: "assistant", Content: json.RawMessage(`"answer"`), ReasoningContent: "private reasoning"},
			{Role: "assistant", Content: json.RawMessage(`"second"`), ReasoningContent: "more reasoning"},
		},
	}
	out := p.prepareChatRequest(req, false)
	for i, message := range out.Messages {
		if message.Role == "assistant" && message.ReasoningContent != "" {
			t.Fatalf("out.Messages[%d].ReasoningContent = %q, want empty", i, message.ReasoningContent)
		}
	}
	if req.Messages[1].ReasoningContent != "private reasoning" || req.Messages[2].ReasoningContent != "more reasoning" {
		t.Fatalf("caller messages mutated: %+v", req.Messages)
	}
}
