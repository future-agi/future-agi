package accountpool

import (
	"encoding/json"
	"errors"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestTranslateChatToCodexResponses_PreservesMultimodalAndParams(t *testing.T) {
	temp := 0.2
	maxTok := 256
	strict := true
	schemaJSON, _ := json.Marshal(map[string]any{
		"name":   "answer",
		"strict": strict,
		"schema": map[string]any{"type": "object", "properties": map[string]any{"ok": map[string]any{"type": "boolean"}}},
	})
	userContent, _ := json.Marshal([]map[string]any{
		{"type": "text", "text": "Describe this image"},
		{"type": "image_url", "image_url": map[string]any{"url": "https://example.com/pic.png", "detail": "high"}},
	})
	req := &models.ChatCompletionRequest{
		Model:               "openai/gpt-5.3-codex",
		Temperature:         &temp,
		MaxCompletionTokens: &maxTok,
		ResponseFormat: &models.ResponseFormat{
			Type:       "json_schema",
			JSONSchema: schemaJSON,
		},
		Messages: []models.Message{
			{Role: "user", Content: userContent},
		},
		Extra: map[string]json.RawMessage{
			"reasoning_effort": json.RawMessage(`"high"`),
		},
	}

	got, err := TranslateChatToCodexResponses(req)
	if err != nil {
		t.Fatalf("TranslateChatToCodexResponses: %v", err)
	}
	if got.Model != "gpt-5.3-codex" {
		t.Errorf("Model = %q, want gpt-5.3-codex", got.Model)
	}
	if got.Instructions != "" {
		t.Errorf("Instructions = %q, want empty when no system prompt supplied", got.Instructions)
	}
	if got.Temperature == nil || *got.Temperature != 0.2 {
		t.Errorf("Temperature = %v, want 0.2", got.Temperature)
	}
	if got.MaxOutputTokens == nil || *got.MaxOutputTokens != 256 {
		t.Errorf("MaxOutputTokens = %v, want 256", got.MaxOutputTokens)
	}
	if got.Text == nil || got.Text.Format == nil || got.Text.Format.Type != "json_schema" || got.Text.Format.Name != "answer" {
		t.Fatalf("Text.Format = %+v, want json_schema/answer", got.Text)
	}
	if got.Reasoning == nil || got.Reasoning.Effort != "high" {
		t.Fatalf("Reasoning = %+v, want effort=high", got.Reasoning)
	}
	if len(got.Input) != 1 {
		t.Fatalf("len(Input) = %d, want 1", len(got.Input))
	}
	parts, ok := got.Input[0]["content"].([]map[string]any)
	if !ok || len(parts) != 2 {
		t.Fatalf("user content parts = %#v, want 2 parts", got.Input[0]["content"])
	}
	if parts[1]["type"] != "input_image" || parts[1]["image_url"] != "https://example.com/pic.png" || parts[1]["detail"] != "high" {
		t.Errorf("image part = %#v, want input_image with url+detail", parts[1])
	}
}

func TestTranslateChatToCodexResponses_RejectsUnsupportedAndMissingModel(t *testing.T) {
	cases := []struct {
		name     string
		req      *models.ChatCompletionRequest
		wantCode string
	}{
		{
			name:     "missing model",
			req:      &models.ChatCompletionRequest{Model: "  "},
			wantCode: "missing_model",
		},
		{
			name: "input_audio part rejected with 400",
			req: &models.ChatCompletionRequest{
				Model: "gpt-5.3-codex",
				Messages: []models.Message{{
					Role:    "user",
					Content: json.RawMessage(`[{"type":"input_audio","input_audio":{"data":"abc","format":"wav"}}]`),
				}},
			},
			wantCode: "unsupported_content_part",
		},
		{
			name: "audio output rejected with 400",
			req: &models.ChatCompletionRequest{
				Model: "gpt-5.3-codex",
				Audio: &models.AudioConfig{Voice: "alloy", Format: "wav"},
			},
			wantCode: "unsupported_parameter",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			_, err := TranslateChatToCodexResponses(tc.req)
			if err == nil {
				t.Fatalf("expected error, got nil")
			}
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("expected *models.APIError, got %T: %v", err, err)
			}
			if apiErr.Status != http.StatusBadRequest || apiErr.Code != tc.wantCode {
				t.Errorf("APIError = (%d, %q), want (400, %q)", apiErr.Status, apiErr.Code, tc.wantCode)
			}
		})
	}
}
