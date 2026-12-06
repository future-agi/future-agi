package common

import (
	"encoding/json"
	"errors"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// Every refusal PrepareDirectToolPolicy raises is marked as the gateway's own,
// so failover and retry skip it.
func TestPrepareDirectToolPolicyMarksEveryRefusal(t *testing.T) {
	fn := func(name string) models.Tool {
		return models.Tool{Type: "function", Function: models.ToolFunction{Name: name}}
	}
	for _, tc := range []struct {
		name     string
		req      models.ChatCompletionRequest
		support  ToolPolicySupport
		wantCode string
	}{
		{
			name:     "non-direct allowed_callers",
			req:      models.ChatCompletionRequest{Tools: []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f"}, AllowedCallers: []string{"code_execution"}}}},
			wantCode: "unsupported_tool_policy",
		},
		{
			name:     "malformed allowed_tools",
			req:      models.ChatCompletionRequest{ToolChoice: json.RawMessage(`{"type":"allowed_tools","allowed_tools":{"tools":"bad"}}`)},
			wantCode: "invalid_tool_choice",
		},
		{
			name:     "allowed_tools names an undeclared tool",
			req:      models.ChatCompletionRequest{Tools: []models.Tool{fn("f")}, ToolChoice: json.RawMessage(`{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[{"type":"function","name":"missing"}]}}`)},
			wantCode: "invalid_tool_choice",
		},
		{
			name:     "required not enforceable",
			req:      models.ChatCompletionRequest{Tools: []models.Tool{fn("f")}, ToolChoice: json.RawMessage(`"required"`)},
			support:  ToolPolicySupport{Provider: "p"},
			wantCode: "unsupported_tool_policy",
		},
		{
			name:     "unknown mode",
			req:      models.ChatCompletionRequest{Tools: []models.Tool{fn("f")}, ToolChoice: json.RawMessage(`"always"`)},
			wantCode: "invalid_tool_choice",
		},
		{
			name:     "named choice not enforceable",
			req:      models.ChatCompletionRequest{Tools: []models.Tool{fn("f")}, ToolChoice: json.RawMessage(`{"type":"function","function":{"name":"f"}}`)},
			support:  ToolPolicySupport{Provider: "p"},
			wantCode: "unsupported_tool_policy",
		},
		{
			name: "parallel_tool_calls=false not enforceable",
			req: func() models.ChatCompletionRequest {
				off := false
				return models.ChatCompletionRequest{Tools: []models.Tool{fn("f")}, ParallelToolCalls: &off}
			}(),
			support:  ToolPolicySupport{Provider: "p"},
			wantCode: "unsupported_tool_policy",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := PrepareDirectToolPolicy(&tc.req, tc.support)
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("want an APIError, got %v", err)
			}
			if apiErr.Code != tc.wantCode || !apiErr.IsToolRefusal() || !routing.IsGatewayToolRefusal(err) || apiErr.Status != 400 {
				t.Errorf("got %d %q marked=%v, want a marked 400 %q", apiErr.Status, apiErr.Code, apiErr.IsToolRefusal(), tc.wantCode)
			}
		})
	}
}
