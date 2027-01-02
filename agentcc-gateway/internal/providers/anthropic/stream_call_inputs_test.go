package anthropic

import (
	"fmt"
	"strings"
	"testing"
)

// A chat client reads the arguments of a streamed call as JSON, so a call without any
// ends with {}. The last call of an answer that was cut keeps its empty text: its
// arguments can be what is missing.
func TestStreamedCallsWithoutArguments(t *testing.T) {
	const start = `{"type":"content_block_start","index":%d,"content_block":{"type":"tool_use","id":"t%d","name":"now","input":{}}}`
	for _, tc := range []struct {
		name, reason string
		pieces       []string // of each call
		want         []string
	}{
		{"without any", "tool_use", []string{""}, []string{"{}"}},
		{"beside one with arguments", "tool_use", []string{"", `{"a":1}`, ""}, []string{"{}", `{"a":1}`, "{}"}},
		{"empty ones that the model wrote", "tool_use", []string{"{}"}, []string{"{}"}},
		{"cut at the limit", "max_tokens", []string{"", ""}, []string{"{}", ""}},
		{"cut in the arguments", "max_tokens", []string{`{"a`}, []string{`{"a`}},
	} {
		var lines []string
		say := func(event string) { lines = append(lines, "data: "+event, "") }
		say(`{"type":"message_start","message":{"id":"m","model":"c","usage":{"input_tokens":1}}}`)
		for i, piece := range tc.pieces {
			say(fmt.Sprintf(start, i, i))
			say(fmt.Sprintf(`{"type":"content_block_delta","index":%d,"delta":{"type":"input_json_delta","partial_json":""}}`, i))
			if piece != "" {
				say(fmt.Sprintf(`{"type":"content_block_delta","index":%d,"delta":{"type":"input_json_delta","partial_json":%q}}`, i, piece))
			}
			say(fmt.Sprintf(`{"type":"content_block_stop","index":%d}`, i))
		}
		say(`{"type":"message_delta","delta":{"stop_reason":"` + tc.reason + `"},"usage":{"output_tokens":1}}`)
		say(`{"type":"message_stop"}`)
		chunks, done, err := parseSSELines(lines, newStreamState())
		if err != nil || !done {
			t.Fatalf("%s: done = %v, err = %v", tc.name, done, err)
		}
		got := make([]string, len(tc.pieces))
		for _, chunk := range chunks {
			for _, choice := range chunk.Choices {
				for _, call := range choice.Delta.ToolCalls {
					got[call.Index] += call.Function.Arguments
				}
			}
		}
		if strings.Join(got, "|") != strings.Join(tc.want, "|") {
			t.Errorf("%s: arguments %q, want %q", tc.name, got, tc.want)
		}
	}
}

// Arguments that come whole with the start of a call are not lost, also when the answer
// was cut after them. Pieces that follow count instead of them.
func TestStreamedCallsWithArgumentsInTheirStart(t *testing.T) {
	start := func(index int, input string) string {
		return fmt.Sprintf(`{"type":"content_block_start","index":%d,"content_block":{"type":"tool_use","id":"t%d","name":"look","input":%s}}`, index, index, input)
	}
	for _, reason := range []string{"tool_use", "max_tokens"} {
		events := []string{
			`{"type":"message_start","message":{"id":"m","model":"c","usage":{"input_tokens":1}}}`,
			start(0, `{"a":1}`),
			start(1, `{"a":2}`),
			`{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\"a\":3}"}}`,
			start(2, `null`),
			start(3, `{"a":4}`),
			`{"type":"message_delta","delta":{"stop_reason":"` + reason + `"},"usage":{"output_tokens":1}}`,
		}
		got := make([]string, 4)
		state := newStreamState()
		for _, event := range events {
			chunk, _, err := state.parseSSELine("", event)
			if err != nil {
				t.Fatal(err)
			}
			if chunk == nil {
				continue
			}
			for _, call := range chunk.Choices[0].Delta.ToolCalls {
				got[call.Index] += call.Function.Arguments
			}
		}
		if want := `{"a":1}|{"a":3}|{}|{"a":4}`; strings.Join(got, "|") != want {
			t.Errorf("%s: arguments %q, want %s", reason, got, want)
		}
	}
}
