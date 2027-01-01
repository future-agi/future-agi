package gemini

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestTranslateRequestNormalizesLegacyFunctionCall(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model: "gemini-2.5-flash",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Check weather"`)},
			{Role: "assistant", FunctionCall: &models.FunctionCall{Name: "get_weather", Arguments: `{"city":"NYC"}`}},
			{Role: "function", Name: "get_weather", Content: json.RawMessage(`"72F"`)},
		},
	}

	gr, _, _ := translateRequest(req)
	if len(gr.Contents) != 3 {
		t.Fatalf("len(gr.Contents) = %d, want 3", len(gr.Contents))
	}
	var gotCall bool
	for _, p := range gr.Contents[1].Parts {
		if p.FunctionCall != nil && p.FunctionCall.Name == "get_weather" {
			gotCall = true
		}
	}
	if !gotCall {
		t.Fatalf("missing functionCall part in model turn: %+v", gr.Contents[1].Parts)
	}
	var gotResp bool
	for _, p := range gr.Contents[2].Parts {
		if p.FunctionResponse != nil && p.FunctionResponse.Name == "get_weather" {
			gotResp = true
		}
	}
	if !gotResp {
		t.Fatalf("missing functionResponse part in tool turn: %+v", gr.Contents[2].Parts)
	}
}
