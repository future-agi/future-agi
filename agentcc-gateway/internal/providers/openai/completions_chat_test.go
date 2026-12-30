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

func TestOpenAI_StreamTextCompletion_SSEAndUsage(t *testing.T) {
	var gotPath string
	var gotBody map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		raw, _ := io.ReadAll(r.Body)
		_ = json.Unmarshal(raw, &gotBody)
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: {\"id\":\"cmpl-1\",\"object\":\"text_completion\",\"created\":1,\"model\":\"gpt-3.5-turbo-instruct\",\"choices\":[{\"index\":0,\"text\":\"Hello \",\"finish_reason\":null}]}\n\n")
		_, _ = io.WriteString(w, "data: {\"id\":\"cmpl-1\",\"object\":\"text_completion\",\"created\":1,\"model\":\"gpt-3.5-turbo-instruct\",\"choices\":[{\"index\":0,\"text\":\"world\",\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":3,\"completion_tokens\":2,\"total_tokens\":5}}\n\n")
		_, _ = io.WriteString(w, "data: [DONE]\n\n")
	}))
	t.Cleanup(srv.Close)

	p, err := New("openai", config.ProviderConfig{BaseURL: srv.URL, APIKey: "k"})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	t.Cleanup(func() { _ = p.Close() })

	chunks, errs := p.StreamTextCompletion(context.Background(), &models.CompletionRequest{
		Model:  "gpt-3.5-turbo-instruct",
		Prompt: json.RawMessage(`"Say hello"`),
		Stream: true,
	})

	var text strings.Builder
	var usage *models.Usage
	for c := range chunks {
		for _, ch := range c.Choices {
			text.WriteString(ch.Text)
		}
		if c.Usage != nil {
			usage = c.Usage
		}
	}
	for e := range errs {
		if e != nil {
			t.Fatalf("unexpected stream error: %v", e)
		}
	}
	if gotPath != "/v1/completions" {
		t.Fatalf("path = %q, want /v1/completions", gotPath)
	}
	if text.String() != "Hello world" {
		t.Fatalf("text = %q, want %q", text.String(), "Hello world")
	}
	if usage == nil || usage.TotalTokens != 5 {
		t.Fatalf("usage = %+v, want total_tokens=5", usage)
	}
}

func TestOpenAI_ChatCompletionViaCompletions_InstructModel(t *testing.T) {
	var gotPath string
	var gotPrompt string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		var body struct {
			Prompt string `json:"prompt"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		gotPrompt = body.Prompt
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"cmpl-2","object":"text_completion","created":10,"model":"gpt-3.5-turbo-instruct","choices":[{"index":0,"text":"Hi there","finish_reason":"stop"}],"usage":{"prompt_tokens":4,"completion_tokens":2,"total_tokens":6}}`)
	}))
	t.Cleanup(srv.Close)

	p, err := New("openai", config.ProviderConfig{BaseURL: srv.URL, APIKey: "k"})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	t.Cleanup(func() { _ = p.Close() })

	resp, err := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "gpt-3.5-turbo-instruct",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"Say hi"`)}},
	})
	if err != nil {
		t.Fatalf("ChatCompletion: %v", err)
	}
	if gotPath != "/v1/completions" {
		t.Fatalf("path = %q, want /v1/completions", gotPath)
	}
	if gotPrompt != "Say hi" {
		t.Fatalf("prompt = %q, want %q", gotPrompt, "Say hi")
	}
	if len(resp.Choices) != 1 || models.AnswerText(resp.Choices[0].Message.Content) != "Hi there" {
		t.Fatalf("unexpected response: %+v", resp)
	}
}

func TestOpenAI_StreamChatCompletionViaCompletions_InstructModel(t *testing.T) {
	var gotPath string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: {\"id\":\"cmpl-3\",\"object\":\"text_completion\",\"created\":10,\"model\":\"davinci-002\",\"choices\":[{\"index\":0,\"text\":\"ok\",\"finish_reason\":\"stop\"}]}\n\n")
		_, _ = io.WriteString(w, "data: [DONE]\n\n")
	}))
	t.Cleanup(srv.Close)

	p, err := New("openai", config.ProviderConfig{BaseURL: srv.URL, APIKey: "k"})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	t.Cleanup(func() { _ = p.Close() })

	chunks, errs := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "davinci-002",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"ping"`)}},
		Stream:   true,
	})

	var out strings.Builder
	var sawRole bool
	for c := range chunks {
		for _, ch := range c.Choices {
			if ch.Delta.Role == "assistant" {
				sawRole = true
			}
			if ch.Delta.Content != nil {
				out.WriteString(*ch.Delta.Content)
			}
		}
	}
	for e := range errs {
		if e != nil {
			t.Fatalf("stream error: %v", e)
		}
	}
	if gotPath != "/v1/completions" {
		t.Fatalf("path = %q, want /v1/completions", gotPath)
	}
	if !sawRole || out.String() != "ok" {
		t.Fatalf("sawRole=%v out=%q, want true and \"ok\"", sawRole, out.String())
	}
}

func TestOpenAI_ChatViaCompletions_RefusesToolsWith400(t *testing.T) {
	p, err := New("openai", config.ProviderConfig{BaseURL: "http://127.0.0.1:1", APIKey: "k"})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	t.Cleanup(func() { _ = p.Close() })

	_, err = p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "babbage-002",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		Tools:    []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f"}}},
	})
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr.Status != http.StatusBadRequest || apiErr.Code != "unsupported_over_completions" {
		t.Fatalf("expected 400 unsupported_over_completions, got %v", err)
	}
}
