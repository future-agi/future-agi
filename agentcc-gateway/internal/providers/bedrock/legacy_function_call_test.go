package bedrock

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestTranslateAndConverseNormalizeLegacyFunctionCall(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "anthropic.claude-3-5-sonnet-20241022-v2:0",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Check weather"`)},
			{Role: "assistant", FunctionCall: &models.FunctionCall{Name: "get_weather", Arguments: `{"city":"NYC"}`}},
			{Role: "function", Name: "get_weather", Content: json.RawMessage(`"72F"`)},
		},
	}

	t.Run("messages", func(t *testing.T) {
		br, _ := translateRequest(req)
		if len(br.Messages) != 3 {
			t.Fatalf("len(br.Messages) = %d, want 3", len(br.Messages))
		}
		var assistantBlocks []struct {
			Type string `json:"type"`
			ID   string `json:"id"`
			Name string `json:"name"`
		}
		if err := json.Unmarshal(br.Messages[1].Content, &assistantBlocks); err != nil {
			t.Fatalf("unmarshal assistant blocks: %v", err)
		}
		var toolUseID string
		for _, b := range assistantBlocks {
			if b.Type == "tool_use" && b.Name == "get_weather" {
				toolUseID = b.ID
			}
		}
		if toolUseID == "" {
			t.Fatalf("missing tool_use block for legacy function_call: %+v", assistantBlocks)
		}

		var resultBlocks []struct {
			Type      string `json:"type"`
			ToolUseID string `json:"tool_use_id"`
		}
		if err := json.Unmarshal(br.Messages[2].Content, &resultBlocks); err != nil {
			t.Fatalf("unmarshal tool_result blocks: %v", err)
		}
		if len(resultBlocks) != 1 || resultBlocks[0].Type != "tool_result" || resultBlocks[0].ToolUseID != toolUseID {
			t.Fatalf("tool_result blocks = %+v, want tool_use_id %q", resultBlocks, toolUseID)
		}
	})

	t.Run("converse", func(t *testing.T) {
		req.Tools = []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "get_weather"}}}
		cr, _ := buildConverseRequest(req)
		if len(cr.Messages) != 3 {
			t.Fatalf("len(cr.Messages) = %d, want 3", len(cr.Messages))
		}
		var toolUseID string
		for _, part := range cr.Messages[1].Content {
			if part.ToolUse != nil && part.ToolUse.Name == "get_weather" {
				toolUseID = part.ToolUse.ToolUseID
			}
		}
		if toolUseID == "" {
			t.Fatalf("missing toolUse part for legacy function_call: %+v", cr.Messages[1].Content)
		}
		if len(cr.Messages[2].Content) != 1 || cr.Messages[2].Content[0].ToolResult == nil || cr.Messages[2].Content[0].ToolResult.ToolUseID != toolUseID {
			t.Fatalf("toolResult parts = %+v, want toolUseId %q", cr.Messages[2].Content, toolUseID)
		}
	})
}
