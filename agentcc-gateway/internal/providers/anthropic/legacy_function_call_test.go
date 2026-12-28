package anthropic

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestTranslateRequestNormalizesLegacyFunctionCall(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "claude-sonnet-4-20250514",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Check weather"`)},
			{Role: "assistant", FunctionCall: &models.FunctionCall{Name: "get_weather", Arguments: `{"city":"NYC"}`}},
			{Role: "function", Name: "get_weather", Content: json.RawMessage(`"72F"`)},
		},
	}

	ar, err := translateRequest(req)
	if err != nil {
		t.Fatalf("translateRequest: %v", err)
	}
	if len(ar.Messages) != 3 {
		t.Fatalf("len(ar.Messages) = %d, want 3", len(ar.Messages))
	}

	var assistantBlocks []anthropicContentBlock
	if err := json.Unmarshal(ar.Messages[1].Content, &assistantBlocks); err != nil {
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

	var resultBlocks []anthropicContentBlock
	if err := json.Unmarshal(ar.Messages[2].Content, &resultBlocks); err != nil {
		t.Fatalf("unmarshal tool_result blocks: %v", err)
	}
	if len(resultBlocks) != 1 || resultBlocks[0].Type != "tool_result" || resultBlocks[0].ToolUseID != toolUseID {
		t.Fatalf("tool_result blocks = %+v, want tool_use_id %q", resultBlocks, toolUseID)
	}
}
