package gemini

import (
	"encoding/json"
	"errors"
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
		{"tool Gemini cannot serve", UnsupportedToolError(models.Tool{Type: "computer_use"}), "unsupported_tool"},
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
