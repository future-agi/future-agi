package gemini

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The end of an answer in Google's format says when a call was cut off, whole and streamed,
// also when the provider ended it as if the call were ready.
func TestTheEndSaysWhenACallWasCut(t *testing.T) {
	const cut, whole = `{"command":"build","dry_run":tru`, `{"command":"build","dry_run":true}`
	for _, tc := range []struct{ finish, arguments, want, args string }{
		{"tool_calls", cut, "MAX_TOKENS", `{}`},
		{"stop", cut, "MAX_TOKENS", `{}`},
		{"length", cut, "MAX_TOKENS", `{}`},
		{"content_filter", cut, "SAFETY", `{}`},
		{"tool_calls", whole, "STOP", whole},
		{"length", whole, "MAX_TOKENS", whole},
		{"tool_calls", ``, "STOP", `{}`},
		{"tool_calls", `{'command': 'build'}`, "STOP", `{}`},
		{"", cut, "MAX_TOKENS", `{}`}, // the stream ends without a reason
		{"", whole, "STOP", whole},
	} {
		plain, err := New().ResponseFromCanonical(&models.ChatCompletionResponse{Model: "m", Choices: []models.Choice{{
			Message:      models.Message{Role: "assistant", ToolCalls: []models.ToolCall{{ID: "c", Type: "function", Function: models.FunctionCall{Name: "run", Arguments: tc.arguments}}}},
			FinishReason: tc.finish,
		}}})
		if err != nil {
			t.Fatal(err)
		}
		chunks := make(chan models.StreamChunk, 5)
		add := func(delta models.Delta, finish *string) {
			chunks <- models.StreamChunk{ID: "c", Model: "m", Choices: []models.StreamChoice{{Delta: delta, FinishReason: finish}}}
		}
		half := len(tc.arguments) / 2
		add(models.Delta{ToolCalls: []models.ToolCallDelta{{Index: 0, ID: "c", Function: &models.FunctionCallDelta{Name: "run", Arguments: tc.arguments[:half]}}}}, nil)
		add(models.Delta{ToolCalls: []models.ToolCallDelta{{Index: 0, Function: &models.FunctionCallDelta{Arguments: tc.arguments[half:]}}}}, nil)
		if tc.finish != "" {
			add(models.Delta{}, &tc.finish)
		}
		close(chunks)
		events, errs := New().StreamEventsFromCanonical(t.Context(), &models.RequestContext{}, chunks)
		streamed := ""
		for event := range events {
			streamed += string(event)
		}
		if err := <-errs; err != nil {
			t.Fatal(err)
		}
		for form, answer := range map[string]string{"plain": string(plain), "streamed": streamed} {
			args, _ := json.Marshal(json.RawMessage(tc.args))
			if !strings.Contains(answer, `"finishReason":"`+tc.want+`"`) || strings.Count(answer, "finishReason") != 1 || !strings.Contains(answer, `"name":"run","args":`+string(args)) {
				t.Errorf("%s, %q with %q: want %s and %s: %s", form, tc.finish, tc.arguments, tc.want, args, answer)
			}
		}
	}
}
