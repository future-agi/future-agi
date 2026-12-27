package gemini

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// plainAnswer and streamedAnswer are an answer with a text, when there is one, and calls
// with these arguments, in Google's format.
func plainAnswer(t *testing.T, finish, text string, arguments ...string) string {
	t.Helper()
	message := models.Message{Role: "assistant"}
	if text != "" {
		message.Content, _ = json.Marshal(text)
	}
	for i, args := range arguments {
		message.ToolCalls = append(message.ToolCalls, models.ToolCall{ID: fmt.Sprint("c", i+1), Type: "function", Function: models.FunctionCall{Name: "run", Arguments: args}})
	}
	body, err := New().ResponseFromCanonical(&models.ChatCompletionResponse{Model: "m", Choices: []models.Choice{{Message: message, FinishReason: finish}}})
	if err != nil {
		t.Fatal(err)
	}
	return string(body)
}

func streamedAnswer(t *testing.T, finish, text string, arguments ...string) string {
	t.Helper()
	chunks := make(chan models.StreamChunk, 2+2*len(arguments))
	add := func(delta models.Delta, finish *string) {
		chunks <- models.StreamChunk{ID: "c", Model: "m", Choices: []models.StreamChoice{{Delta: delta, FinishReason: finish}}}
	}
	if text != "" {
		add(models.Delta{Content: &text}, nil)
	}
	for i, args := range arguments {
		half := len(args) / 2
		add(models.Delta{ToolCalls: []models.ToolCallDelta{{Index: i, ID: fmt.Sprint("c", i+1), Function: &models.FunctionCallDelta{Name: "run", Arguments: args[:half]}}}}, nil)
		add(models.Delta{ToolCalls: []models.ToolCallDelta{{Index: i, Function: &models.FunctionCallDelta{Arguments: args[half:]}}}}, nil)
	}
	if finish != "" {
		add(models.Delta{}, &finish)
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
	return streamed
}

// A client in Google's format gets no call that the model did not write whole. One that was
// cut off or cannot be read is left out, the calls and the text beside it stay, and the end
// says why, also when the provider ended the answer as if the call were ready.
func TestACallThatCannotBeReadIsLeftOut(t *testing.T) {
	const cut, whole, broken = `{"command":"build","dry_run":tru`, `{"command":"build","dry_run":true}`, `{'command': 'build'}`
	call := func(n int, args string) string {
		return fmt.Sprintf(`{"functionCall":{"id":"c%d","name":"run","args":%s}}`, n, args)
	}
	const text, none = `{"text":"I run it."}`, `{"text":""}`
	for _, tc := range []struct {
		finish, text string
		arguments    []string
		want         string // the finishReason
		parts        []string
	}{
		{"tool_calls", "I run it.", []string{cut}, "MAX_TOKENS", []string{text}},
		{"length", "I run it.", []string{cut}, "MAX_TOKENS", []string{text}},
		{"stop", "", []string{cut}, "MAX_TOKENS", nil},
		{"", "", []string{cut}, "MAX_TOKENS", nil}, // the stream ends without a reason
		{"content_filter", "I run it.", []string{cut}, "SAFETY", []string{text}},
		{"content_filter", "", []string{cut}, "SAFETY", nil},
		{"length", "", []string{whole, cut}, "MAX_TOKENS", []string{call(1, whole)}},
		{"tool_calls", "I run it.", []string{whole, whole, cut}, "MAX_TOKENS", []string{text, call(1, whole), call(2, whole)}},
		{"tool_calls", "", []string{cut, whole}, "MAX_TOKENS", []string{call(2, whole)}},
		{"tool_calls", "I run it.", []string{broken}, "MALFORMED_FUNCTION_CALL", []string{text}},
		{"tool_calls", "", []string{broken}, "MALFORMED_FUNCTION_CALL", nil},
		{"tool_calls", "", []string{broken, whole}, "MALFORMED_FUNCTION_CALL", []string{call(2, whole)}},
		{"length", "", []string{broken}, "MAX_TOKENS", nil},
		{"tool_calls", "", []string{whole}, "STOP", []string{call(1, whole)}},
		{"length", "", []string{whole}, "MAX_TOKENS", []string{call(1, whole)}},
		{"tool_calls", "", []string{``}, "STOP", []string{call(1, `{}`)}}, // it has no parameters
		{"tool_calls", "", []string{` `}, "STOP", []string{call(1, `{}`)}},
		{"tool_calls", "", []string{`{}`}, "STOP", []string{call(1, `{}`)}},
		{"length", "", []string{``}, "MAX_TOKENS", []string{call(1, `{}`)}},
	} {
		for form, answer := range map[string]string{"plain": plainAnswer(t, tc.finish, tc.text, tc.arguments...), "streamed": streamedAnswer(t, tc.finish, tc.text, tc.arguments...)} {
			calls := strings.Count(strings.Join(tc.parts, ","), "functionCall")
			if !strings.Contains(answer, `"finishReason":"`+tc.want+`"`) || strings.Count(answer, "finishReason") != 1 || strings.Count(answer, "functionCall") != calls {
				t.Errorf("%s, %q with %q: want %s and %d calls: %s", form, tc.finish, tc.arguments, tc.want, calls, answer)
			}
			for _, part := range tc.parts {
				if !strings.Contains(answer, part) {
					t.Errorf("%s, %q with %q: no %s in %s", form, tc.finish, tc.arguments, part, answer)
				}
			}
			// Nothing is left: an empty text, and nothing in a blocked answer.
			if len(tc.parts) == 0 && strings.Contains(answer, `"parts":[`+none+`]`) == (tc.want == "SAFETY") {
				t.Errorf("%s, %q with %q: the turn without a part is %s", form, tc.finish, tc.arguments, answer)
			}
		}
	}
}

// Some servers write a finish_reason on every chunk, and a piece of a call can come after
// the end went out. When that call is left out, a last event says why.
func TestALateCallThatCannotBeReadIsLeftOut(t *testing.T) {
	stop := "stop"
	chunks := make(chan models.StreamChunk, 2)
	chunks <- models.StreamChunk{ID: "c", Model: "m", Choices: []models.StreamChoice{{FinishReason: &stop}}, Usage: &models.Usage{PromptTokens: 5, CompletionTokens: 3, TotalTokens: 8}}
	chunks <- models.StreamChunk{ID: "c", Model: "m", Choices: []models.StreamChoice{{Delta: models.Delta{ToolCalls: []models.ToolCallDelta{{Index: 0, ID: "c1", Function: &models.FunctionCallDelta{Name: "run", Arguments: `{"command":"bu`}}}}}}}
	close(chunks)
	events, _ := New().StreamEventsFromCanonical(t.Context(), &models.RequestContext{}, chunks)
	all := ""
	for event := range events {
		all += string(event)
	}
	if strings.Contains(all, "functionCall") || !strings.Contains(all[strings.LastIndex(all, "data: "):], `"finishReason":"MAX_TOKENS"`) {
		t.Errorf("the stream is %s", all)
	}
}
