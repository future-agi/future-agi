package eligibility

import (
	"encoding/json"
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestEligibilityRecognizesLegacyFunctionCallAndFunctions(t *testing.T) {
	reqWithCall := &models.ChatCompletionRequest{
		Model: "gemini-2.5-flash",
		Messages: []models.Message{
			{Role: "assistant", FunctionCall: &models.FunctionCall{Name: "get_weather", Arguments: `{}`}},
		},
	}
	if !hasUnsignedToolCall(reqWithCall, false) {
		t.Error("hasUnsignedToolCall(false) = false for legacy function_call, want true")
	}
	if !hasUnsignedToolCall(reqWithCall, true) {
		t.Error("hasUnsignedToolCall(true) = false for legacy function_call, want true")
	}

	reqWithFunctions := &models.ChatCompletionRequest{
		Model: "gpt-4o",
		Extra: map[string]json.RawMessage{
			"functions": json.RawMessage(`[{"name":"get_weather","parameters":{"type":"object"}}]`),
		},
	}
	var buf [maxRequestParams]string
	params := requestParameters(reqWithFunctions, buf[:0])
	if !slices.Contains(params, "tools") {
		t.Errorf("requestParameters = %v, want \"tools\" for legacy functions", params)
	}
}
