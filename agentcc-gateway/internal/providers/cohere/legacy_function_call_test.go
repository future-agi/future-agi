package cohere

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestTranslateRequestNormalizesLegacyFunctionCall(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "command-r-plus",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Check weather"`)},
			{Role: "assistant", FunctionCall: &models.FunctionCall{Name: "get_weather", Arguments: `{"city":"NYC"}`}},
			{Role: "function", Name: "get_weather", Content: json.RawMessage(`"72F"`)},
		},
	}

	cr := translateRequest(req)
	if len(cr.Messages) != 3 {
		t.Fatalf("len(cr.Messages) = %d, want 3", len(cr.Messages))
	}
	if len(cr.Messages[1].ToolCalls) != 1 || cr.Messages[1].ToolCalls[0].Function.Name != "get_weather" {
		t.Fatalf("assistant message tool_calls = %+v, want get_weather", cr.Messages[1].ToolCalls)
	}
	callID := cr.Messages[1].ToolCalls[0].ID
	if callID == "" {
		t.Fatal("missing synthetic tool_call ID")
	}
	if cr.Messages[2].Role != "tool" || cr.Messages[2].ToolCallID != callID {
		t.Fatalf("tool message = %+v, want role=tool and tool_call_id=%q", cr.Messages[2], callID)
	}
}
