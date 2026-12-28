package cohere

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A call without arguments has the arguments {}, streamed or not. The last call of an
// answer that was cut keeps its empty text.
func TestCallsWithoutArguments(t *testing.T) {
	for reason, want := range map[string]string{"TOOL_CALL": `{}|{"a":1}|{}`, "MAX_TOKENS": `{}|{"a":1}|`} {
		call := func(arguments string) cohereToolCall {
			return cohereToolCall{ID: "t", Type: "function", Function: cohereToolCallFunc{Name: "now", Arguments: arguments}}
		}
		resp := &cohereResponse{FinishReason: reason}
		resp.Message.ToolCalls = []cohereToolCall{call(""), call(`{"a":1}`), call("")}
		var got []string
		for _, tc := range translateResponse(resp, "m").Choices[0].Message.ToolCalls {
			got = append(got, tc.Function.Arguments)
		}
		if strings.Join(got, "|") != want {
			t.Errorf("%s: arguments %q, want %s", reason, got, want)
		}

		const start = `{"type":"tool-call-start","delta":{"message":{"tool_calls":{"id":"t","type":"function","function":{"name":"now","arguments":""}}}}}`
		state, streamed := newStreamState("m"), make([]string, 3)
		for _, event := range []string{start, start,
			`{"type":"tool-call-delta","delta":{"message":{"tool_calls":{"function":{"arguments":"{\"a\":1}"}}}}}`, start,
			`{"type":"message-end","delta":{"finish_reason":"` + reason + `"}}`} {
			chunk, _, err := state.parseStreamData(event)
			if err != nil {
				t.Fatal(err)
			}
			var calls []models.ToolCallDelta
			if chunk != nil {
				calls = chunk.Choices[0].Delta.ToolCalls
			}
			for _, tc := range calls {
				streamed[tc.Index] += tc.Function.Arguments
			}
		}
		if strings.Join(streamed, "|") != want {
			t.Errorf("%s, streamed: arguments %q, want %s", reason, streamed, want)
		}
	}
}
