package gemini

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestGeminiStrictAndParallelToolPolicyRefused400(t *testing.T) {
	p, err := New("gemini", config.ProviderConfig{APIKey: "test-key", BaseURL: "http://127.0.0.1:1"})
	if err != nil {
		t.Fatal(err)
	}
	strictTrue := true
	strictFalse := false
	parallelFalse := false
	mixedTools := []models.Tool{
		{Type: "function", Function: models.ToolFunction{Name: "strict_fn", Strict: &strictTrue, Parameters: json.RawMessage(`{"type":"object","properties":{"q":{"type":"string"}},"required":["q"],"additionalProperties":false}`)}},
		{Type: "function", Function: models.ToolFunction{Name: "loose_fn", Strict: &strictFalse, Parameters: json.RawMessage(`{"type":"object","properties":{"q":{"type":"string"}}}`)}},
	}
	cases := []struct {
		name string
		req  models.ChatCompletionRequest
	}{
		{
			name: "mixed strict and non-strict with unset tool_choice",
			req:  models.ChatCompletionRequest{Model: "gemini-2.5-flash", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}, Tools: mixedTools},
		},
		{
			name: "mixed strict and non-strict with auto tool_choice",
			req:  models.ChatCompletionRequest{Model: "gemini-2.5-flash", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}, Tools: mixedTools, ToolChoice: json.RawMessage(`"auto"`)},
		},
		{
			name: "parallel_tool_calls false with callable tools",
			req:  models.ChatCompletionRequest{Model: "gemini-2.5-flash", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}, Tools: mixedTools[:1], ParallelToolCalls: &parallelFalse},
		},
		{
			name: "native disable_parallel_tool_use true",
			req:  models.ChatCompletionRequest{Model: "gemini-2.5-flash", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}, Tools: mixedTools[:1], ToolChoice: json.RawMessage(`{"type":"any","disable_parallel_tool_use":true}`)},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			req := tc.req
			_, err := p.ChatCompletion(context.Background(), &req)
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) || apiErr.Status != http.StatusBadRequest || apiErr.Code != "unsupported_tool_policy" {
				t.Fatalf("non-stream: got %v, want 400 unsupported_tool_policy", err)
			}

			streamReq := tc.req
			streamReq.Stream = true
			chunks, errs := p.StreamChatCompletion(context.Background(), &streamReq)
			for range chunks {
				t.Fatal("unexpected streaming chunk on refused tool policy")
			}
			streamErr := <-errs
			apiErr = nil
			if !errors.As(streamErr, &apiErr) || apiErr.Status != http.StatusBadRequest || apiErr.Code != "unsupported_tool_policy" {
				t.Fatalf("stream: got %v, want 400 unsupported_tool_policy", streamErr)
			}
		})
	}
}
