package anthropic

import (
	"bytes"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// streamOf is the events of a stream with a text and calls, whose arguments come in pieces
// of size bytes, first without the call's name when apart, and end with finish.
func streamOf(t *testing.T, finish string, size int, apart bool, arguments ...string) []byte {
	t.Helper()
	text := "I run it."
	var all []models.StreamChunk
	add := func(delta models.Delta, finish *string) {
		all = append(all, models.StreamChunk{ID: "c", Model: "m", Choices: []models.StreamChoice{{Delta: delta, FinishReason: finish}}})
	}
	add(models.Delta{Content: &text}, nil)
	for i, args := range arguments {
		call := models.ToolCallDelta{Index: i, ID: "call_" + string(rune('1'+i)), Function: &models.FunctionCallDelta{Name: "run"}}
		if !apart {
			n := min(size, len(args))
			call.Function.Arguments, args = args[:n], args[n:]
		}
		add(models.Delta{ToolCalls: []models.ToolCallDelta{call}}, nil)
		for len(args) > 0 {
			n := min(size, len(args))
			add(models.Delta{ToolCalls: []models.ToolCallDelta{{Index: i, Function: &models.FunctionCallDelta{Arguments: args[:n]}}}}, nil)
			args = args[n:]
		}
	}
	add(models.Delta{}, &finish)
	all = append(all, models.StreamChunk{ID: "c", Model: "m", Usage: &models.Usage{PromptTokens: 5, CompletionTokens: 30, TotalTokens: 35}})
	chunks := make(chan models.StreamChunk, len(all))
	for _, chunk := range all {
		chunks <- chunk
	}
	close(chunks)
	events, errs := New().StreamEventsFromCanonical(t.Context(), &models.RequestContext{}, chunks)
	var out bytes.Buffer
	for event := range events {
		out.Write(event)
	}
	if err := <-errs; err != nil {
		t.Fatal(err)
	}
	return out.Bytes()
}

// A stream with a call that was cut off is the one that it is when the provider says
// length, byte for byte, whatever the provider said beside it, or when it said nothing, but
// for a refusal. Every other stream has the provider's own reason, or none.
func TestAStreamSaysWhenACallWasCut(t *testing.T) {
	const cut, whole = `{"command":"build \"a\"","dry_run":tru`, `{"command":"build \"a\"","dry_run":true}`
	for _, tc := range []struct {
		finish    string
		arguments []string
		stop      string
	}{
		{"tool_calls", []string{cut}, "max_tokens"},
		{"stop", []string{cut}, "max_tokens"},
		{"length", []string{cut}, "max_tokens"},
		{"content_filter", []string{cut}, "refusal"},
		{"tool_calls", []string{whole, cut}, "max_tokens"},
		{"tool_calls", []string{cut, whole}, "max_tokens"},
		{"tool_calls", []string{whole}, "tool_use"},
		{"tool_calls", []string{whole, whole}, "tool_use"},
		{"tool_calls", []string{``}, "tool_use"},
		{"tool_calls", []string{`{'command': 'build'}`}, "tool_use"},
		{"tool_calls", []string{whole + `}`}, "tool_use"},
		{"stop", []string{whole}, "end_turn"},
		{"length", []string{whole}, "max_tokens"},
		{"tool_calls", nil, "tool_use"},
		{"", []string{cut}, "max_tokens"}, // the stream ends without a reason
		{"", []string{whole, cut}, "max_tokens"},
	} {
		for _, size := range []int{1, 7, 1000} {
			for _, apart := range []bool{false, true} {
				got := streamOf(t, tc.finish, size, apart, tc.arguments...)
				if want := `"delta":{"stop_reason":"` + tc.stop + `"`; !strings.Contains(string(got), want) {
					t.Errorf("%s with %q in pieces of %d: no %s in %s", tc.finish, tc.arguments, size, want, got)
				}
				other := map[string]string{"max_tokens": "length", "refusal": "content_filter", "tool_use": "tool_calls", "end_turn": "stop"}[tc.stop]
				if same := streamOf(t, other, size, apart, tc.arguments...); !bytes.Equal(got, same) {
					t.Errorf("%s with %q in pieces of %d is not the stream of %s:\n%s\n%s", tc.finish, tc.arguments, size, other, got, same)
				}
			}
		}
	}
	for _, arguments := range [][]string{{whole}, {``}, nil} {
		if got := streamOf(t, "", 7, false, arguments...); strings.Contains(string(got), "message_delta") || !strings.Contains(string(got), "message_stop") {
			t.Errorf("without a reason and with %q the stream is %s", arguments, got)
		}
	}
}
