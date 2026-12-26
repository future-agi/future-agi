package openai

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestToResponsesRequestNormalizesLegacyFunctionCall(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "gpt-5",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Check weather"`)},
			{Role: "assistant", FunctionCall: &models.FunctionCall{Name: "get_weather", Arguments: `{"city":"NYC"}`}},
			{Role: "function", Name: "get_weather", Content: json.RawMessage(`"72F"`)},
		},
	}

	out, apiErr := toResponsesRequest(req, false)
	if apiErr != nil {
		t.Fatalf("toResponsesRequest: %v", apiErr)
	}
	var callID string
	var gotOutput bool
	for _, item := range out.Input {
		switch v := item.(type) {
		case responsesFunctionCall:
			if v.Name == "get_weather" {
				callID = v.CallID
			}
		case responsesFunctionCallOutput:
			if callID != "" && v.CallID == callID && v.Output == "72F" {
				gotOutput = true
			}
		}
	}
	if callID == "" || !gotOutput {
		t.Fatalf("responses input = %#v, want paired function_call and function_call_output", out.Input)
	}
}
