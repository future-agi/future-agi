package gemini

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestTranslateRequest_NormalizesEmptyAndMalformedToolCallArgs(t *testing.T) {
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
		t.Run(tc.name, func(t *testing.T) {
			req := &models.ChatCompletionRequest{
				Model: "gemini-2.5-flash",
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
			gr, _, _ := translateRequest(req)
			raw, err := json.Marshal(gr)
			if err != nil {
				t.Fatalf("json.Marshal failed: %v", err)
			}
			if len(raw) == 0 {
				t.Fatal("empty marshaled request")
			}
			var found json.RawMessage
			for _, c := range gr.Contents {
				for _, p := range c.Parts {
					if p.FunctionCall != nil {
						found = p.FunctionCall.Args
					}
				}
			}
			if string(found) != tc.want {
				t.Fatalf("Args = %q, want %q", string(found), tc.want)
			}
		})
	}
}

// The arguments are put in order, and the thought signature of the call stays, which
// Gemini 3 wants back with it.
func TestTranslateRequest_SignedCallWithoutReadableArgs(t *testing.T) {
	for _, args := range []string{"", "null", "{bad", `{"city":`} {
		gr, _, _ := translateRequest(&models.ChatCompletionRequest{
			Model: "gemini-3.8-flash",
			Messages: []models.Message{
				{Role: "user", Content: json.RawMessage(`"weather?"`)},
				{Role: "assistant", ToolCalls: []models.ToolCall{{ID: packToolCallID("call_0123456789abcdef", "c2lnbmVk"), Type: "function",
					Function: models.FunctionCall{Name: "get_weather", Arguments: args}}}},
			},
		})
		raw, err := json.Marshal(gr)
		if err != nil {
			t.Fatalf("%q: %v", args, err)
		}
		calls := 0
		for _, c := range gr.Contents {
			for _, p := range c.Parts {
				if p.FunctionCall == nil {
					continue
				}
				calls++
				if string(p.FunctionCall.Args) != "{}" || p.ThoughtSignature != "c2lnbmVk" {
					t.Errorf("%q: sent %s", args, raw)
				}
			}
		}
		if calls != 1 {
			t.Errorf("%q: %d calls in %s", args, calls, raw)
		}
	}
}
