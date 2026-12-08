package gemini

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// Each refusal the Gemini adapter raises is marked as the gateway's own, so
// failover and retry skip it.
func TestGeminiToolRefusalsAreMarkedAtOrigin(t *testing.T) {
	declared := []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f"}}}
	cases := []struct {
		name     string
		err      error
		wantCode string
	}{
		{"malformed allowed_tools", validateToolPolicy(&models.ChatCompletionRequest{ToolChoice: json.RawMessage(`{"type":"allowed_tools","allowed_tools":{"tools":"bad"}}`)}), "invalid_tool_choice"},
		{"allowed_tools names an undeclared tool", validateToolPolicy(&models.ChatCompletionRequest{Tools: declared, ToolChoice: json.RawMessage(`{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[{"type":"function","name":"missing"}]}}`)}), "invalid_tool_choice"},
		{"non-direct caller policy on a server tool", validateToolPolicy(&models.ChatCompletionRequest{Tools: []models.Tool{{Type: "web_search_20250305", AllowedCallers: []string{"code_execution"}}}}), "unsupported_tool_policy"},
		{"unrecognised tool_choice shape", validateToolPolicy(&models.ChatCompletionRequest{Tools: declared, ToolChoice: json.RawMessage(`{"type":"bogus"}`)}), "invalid_tool_choice"},
		{"unrecognised tool_choice string", validateToolPolicy(&models.ChatCompletionRequest{Tools: declared, ToolChoice: json.RawMessage(`"always"`)}), "invalid_tool_choice"},
		{"tool Gemini cannot serve", RejectUnsupportedTools([]models.Tool{{Type: "computer_use"}}), "unsupported_tool"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var apiErr *models.APIError
			if !errors.As(tc.err, &apiErr) {
				t.Fatalf("want an APIError, got %v", tc.err)
			}
			if apiErr.Code != tc.wantCode || !apiErr.IsToolRefusal() || !routing.IsGatewayToolRefusal(tc.err) || apiErr.Status != 400 {
				t.Errorf("got %d %q marked=%v, want a marked 400 %q", apiErr.Status, apiErr.Code, apiErr.IsToolRefusal(), tc.wantCode)
			}
		})
	}
}

// The refusal for a tool Gemini cannot serve never names the entry's type or
// key: the caller chose them, and the gateway logs the error (its Error text)
// although no upstream call was made.
func TestGeminiUnsupportedToolRefusalDoesNotEchoTheEntry(t *testing.T) {
	const marker = "zq9-private-integration-7f3"
	var keyed models.Tool
	if err := json.Unmarshal([]byte(`{"`+marker+`":{}}`), &keyed); err != nil {
		t.Fatal(err)
	}
	for name, tools := range map[string][]models.Tool{
		"type": {{Type: marker}},
		"key":  {keyed},
	} {
		t.Run(name, func(t *testing.T) {
			apiErr := RejectUnsupportedTools(tools)
			if apiErr == nil || apiErr.Code != "unsupported_tool" || !apiErr.IsToolRefusal() {
				t.Fatalf("got %v, want a marked unsupported_tool refusal", apiErr)
			}
			if strings.Contains(apiErr.Message, marker) || strings.Contains(apiErr.Error(), marker) {
				t.Errorf("refusal echoes the caller's tool entry: %q", apiErr.Message)
			}
		})
	}
}
