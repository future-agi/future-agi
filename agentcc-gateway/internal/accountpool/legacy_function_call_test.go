package accountpool

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestTranslateChatToCodexResponsesNormalizesLegacyFunctionCall(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "gpt-5-codex",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Check weather"`)},
			{Role: "assistant", FunctionCall: &models.FunctionCall{Name: "get_weather", Arguments: `{"city":"NYC"}`}},
			{Role: "function", Name: "get_weather", Content: json.RawMessage(`"72F"`)},
		},
	}

	out, err := TranslateChatToCodexResponses(req)
	if err != nil {
		t.Fatalf("TranslateChatToCodexResponses: %v", err)
	}
	var callID string
	var gotOutput bool
	for _, item := range out.Input {
		switch item["type"] {
		case "function_call":
			if item["name"] == "get_weather" {
				callID, _ = item["call_id"].(string)
			}
		case "function_call_output":
			if id, _ := item["call_id"].(string); callID != "" && id == callID && item["output"] == "72F" {
				gotOutput = true
			}
		}
	}
	if callID == "" || !gotOutput {
		t.Fatalf("codex input = %#v, want paired function_call and function_call_output", out.Input)
	}
}
