package bedrock

import (
	"fmt"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A streamed call without arguments ends with {}, over InvokeModel and over Converse. The
// last call of an answer that was cut keeps its empty text.
func TestStreamedCallsWithoutArguments(t *testing.T) {
	type event struct{ kind, payload string }
	invoke := func(reason string) []event {
		return []event{
			{"", `{"type":"message_start","message":{"id":"m","model":"c"}}`},
			{"", `{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t1","name":"now","input":{}}}`},
			{"", `{"type":"content_block_stop","index":0}`},
			{"", `{"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"t2","name":"look","input":{}}}`},
			{"", `{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\"a\":1}"}}`},
			{"", `{"type":"content_block_stop","index":1}`},
			{"", `{"type":"content_block_start","index":2,"content_block":{"type":"tool_use","id":"t3","name":"now","input":{}}}`},
			{"", `{"type":"content_block_stop","index":2}`},
			{"", `{"type":"message_delta","delta":{"stop_reason":"` + reason + `"},"usage":{"output_tokens":1}}`},
		}
	}
	converse := func(reason string) []event {
		return []event{
			{"messageStart", `{"role":"assistant"}`},
			{"contentBlockStart", `{"contentBlockIndex":0,"start":{"toolUse":{"toolUseId":"t1","name":"now"}}}`},
			{"contentBlockStop", `{"contentBlockIndex":0}`},
			{"contentBlockStart", `{"contentBlockIndex":1,"start":{"toolUse":{"toolUseId":"t2","name":"look"}}}`},
			{"contentBlockDelta", `{"contentBlockIndex":1,"delta":{"toolUse":{"input":"{\"a\":1}"}}}`},
			{"contentBlockStop", `{"contentBlockIndex":1}`},
			{"contentBlockStart", `{"contentBlockIndex":2,"start":{"toolUse":{"toolUseId":"t3","name":"now"}}}`},
			{"contentBlockStop", `{"contentBlockIndex":2}`},
			{"messageStop", `{"stopReason":"` + reason + `"}`},
		}
	}
	for reason, want := range map[string]string{"tool_use": `{}|{"a":1}|{}`, "max_tokens": `{}|{"a":1}|`} {
		for name, events := range map[string][]event{"InvokeModel": invoke(reason), "Converse": converse(reason)} {
			invoked, conversed := newBedrockStreamState("c"), newConverseStreamState("c")
			got := make([]string, 3)
			for _, e := range events {
				msg := &eventStreamMessage{Headers: map[string]string{":message-type": "event", ":event-type": e.kind}, Payload: []byte(e.payload)}
				var chunk *models.StreamChunk
				var err error
				if name == "Converse" {
					chunk, _, err = conversed.parseConverseEvent(msg)
				} else {
					chunk, _, err = invoked.parseStreamPayload(msg)
				}
				if err != nil {
					t.Fatalf("%s: %v", name, err)
				}
				if chunk == nil {
					continue
				}
				for _, call := range chunk.Choices[0].Delta.ToolCalls {
					got[call.Index] += call.Function.Arguments
				}
			}
			if strings.Join(got, "|") != want {
				t.Errorf("%s, %s: arguments %q, want %s", name, reason, got, want)
			}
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
		state := newBedrockStreamState("c")
		for _, event := range events {
			chunk, _, err := state.parseStreamPayload(&eventStreamMessage{Headers: map[string]string{":message-type": "event"}, Payload: []byte(event)})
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
