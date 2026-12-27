package bedrock

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestBedrockTranslate_NormalizesEmptyAndMalformedToolCallArgs(t *testing.T) {
	for _, tc := range []struct {
		name string
		args string
		want string
	}{
		{"empty", "", "{}"},
		{"whitespace", "   ", "{}"},
		{"null", "null", "{}"},
		{"malformed", "{bad", "{}"},
		{"valid_object", `{"city":"NYC"}`, `{"city":"NYC"}`},
	} {
		t.Run("Converse_"+tc.name, func(t *testing.T) {
			req := &models.ChatCompletionRequest{
				Model: "bedrock/us.anthropic.claude-3-5-sonnet-20240620-v1:0",
				Messages: []models.Message{
					{Role: "user", Content: json.RawMessage(`"weather?"`)},
					{
						Role:    "assistant",
						Content: json.RawMessage(`"Checking"`),
						ToolCalls: []models.ToolCall{{
							ID:   "call_1",
							Type: "function",
							Function: models.FunctionCall{
								Name:      "get_weather",
								Arguments: tc.args,
							},
						}},
					},
				},
				Tools: []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "get_weather"}}},
			}
			cr, _ := buildConverseRequest(req)
			if _, err := json.Marshal(cr); err != nil {
				t.Fatalf("json.Marshal(converseRequest) failed: %v", err)
			}
			var found json.RawMessage
			for _, m := range cr.Messages {
				for _, p := range m.Content {
					if p.ToolUse != nil {
						found = p.ToolUse.Input
					}
				}
			}
			if string(found) != tc.want {
				t.Fatalf("Converse ToolUse.Input = %q, want %q", string(found), tc.want)
			}
		})

		t.Run("InvokeModel_"+tc.name, func(t *testing.T) {
			req := &models.ChatCompletionRequest{
				Model: "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0",
				Messages: []models.Message{
					{Role: "user", Content: json.RawMessage(`"weather?"`)},
					{
						Role:    "assistant",
						Content: json.RawMessage(`"Checking"`),
						ToolCalls: []models.ToolCall{{
							ID:   "call_1",
							Type: "function",
							Function: models.FunctionCall{
								Name:      "get_weather",
								Arguments: tc.args,
							},
						}},
					},
				},
			}
			br, _ := translateRequest(req)
			if _, err := json.Marshal(br); err != nil {
				t.Fatalf("json.Marshal(bedrockRequest) failed: %v", err)
			}
			var assistantContent json.RawMessage
			for _, m := range br.Messages {
				if m.Role == "assistant" {
					assistantContent = m.Content
				}
			}
			if len(assistantContent) == 0 || string(assistantContent) == "null" {
				t.Fatalf("InvokeModel assistant Content wiped: %q", string(assistantContent))
			}
			var blocks []bedrockContentBlock
			if err := json.Unmarshal(assistantContent, &blocks); err != nil {
				t.Fatalf("unmarshal assistant blocks: %v", err)
			}
			var found json.RawMessage
			for _, b := range blocks {
				if b.Type == "tool_use" {
					found = b.Input
				}
			}
			if string(found) != tc.want {
				t.Fatalf("InvokeModel tool_use.input = %q, want %q", string(found), tc.want)
			}
		})
	}
}
