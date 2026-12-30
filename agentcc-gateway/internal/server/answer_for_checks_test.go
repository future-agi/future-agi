package server

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// readStream gives the events of a stream to a, as a relay does.
func readStream(a *sseAnswer, stream string) {
	events := streaming.NewEventReader(strings.NewReader(stream))
	for {
		ev, err := events.Next()
		a.read(ev)
		if err != nil {
			return
		}
	}
}

func assembledText(t *testing.T, a *sseAnswer) string {
	t.Helper()
	rc := models.AcquireRequestContext()
	defer rc.Release()
	a.giveTo(t.Context(), rc)
	if rc.Response == nil || len(rc.Response.Choices) == 0 {
		return ""
	}
	var parts []string
	for _, c := range rc.Response.Choices {
		var s string
		if err := json.Unmarshal(c.Message.Content, &s); err != nil {
			t.Fatalf("choice content is not a JSON string: %s", c.Message.Content)
		}
		parts = append(parts, s)
	}
	return strings.Join(parts, "|")
}

const anthropicStream = "event: message_start\r\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"m\",\"usage\":{\"input_tokens\":5}}}\r\n\r\n" +
	"event: content_block_delta\r\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"You can run DROP \"}}\r\n\r\n" +
	"event: content_block_delta\r\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"input_json_delta\",\"partial_json\":\"{}\"}}\r\n\r\n" +
	"event: content_block_delta\r\ndata:{\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"TABLE users;\"}}\r\n\r\n" +
	"event: message_delta\r\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":9}}\r\n\r\n"

// CRLF line ends, a data field with no space after the colon, an event whose data is on
// several lines, lines that end with CR alone and a last event without a line end still
// assemble the text. Tool input deltas are not text.
func TestSSEAnswer_AssemblesTextInEveryFraming(t *testing.T) {
	for name, stream := range map[string]string{
		"CRLF":                anthropicStream,
		"LF":                  strings.ReplaceAll(anthropicStream, "\r\n", "\n"),
		"CR in each event":    strings.ReplaceAll(strings.ReplaceAll(anthropicStream, "\r\n\r\n", "\n\n"), "\r\n", "\r"),
		"no line end at last": strings.TrimRight(anthropicStream, "\r\n"),
		"data on two lines":   strings.ReplaceAll(strings.ReplaceAll(anthropicStream, "\r\n", "\n"), `,"delta":`, ",\ndata: \"delta\":"),
		"no line in between":  strings.ReplaceAll(strings.ReplaceAll(anthropicStream, "\r\n\r\n", "\n"), "\r\n", "\n") + "\n",
	} {
		a := newSSEAnswer(true, newAnthropicEvents)
		readStream(a, stream)
		if got := assembledText(t, a); got != "You can run DROP "+"TABLE users;" {
			t.Errorf("%s assembled %q", name, got)
			continue
		}
		if a.capture.choices[0].finishReason != "stop" {
			t.Errorf("%s: finish reason %q, want stop (end_turn)", name, a.capture.choices[0].finishReason)
		}
	}
}

// Disabled, it costs nothing and gives the checks nothing.
func TestSSEAnswer_DisabledIsInert(t *testing.T) {
	a := newSSEAnswer(false, newAnthropicEvents)
	readStream(a, anthropicStream)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	a.giveTo(t.Context(), rc)
	if rc.Response != nil {
		t.Errorf("a disabled assembly set a response: %+v", rc.Response)
	}
}

// Each Gemini candidate's text lands at its own index; thought summaries are
// not text.
func TestGenAIStreamDelta_KeepsCandidatesApart(t *testing.T) {
	a := newSSEAnswer(true, newGenAIEvents)
	readStream(a, `data: {"candidates":[{"content":{"parts":[{"text":"thinking","thought":true},{"text":"B1 "}]},"index":1},{"content":{"parts":[{"text":"A1 "}]},"index":0}]}`+"\n\n")
	readStream(a, `data: {"candidates":[{"content":{"parts":[{"text":"A2"}]},"index":0}]}`+"\n\n")
	readStream(a, `data: {"candidates":[{"content":{"parts":[{"text":"B2"}]},"finishReason":"MAX_TOKENS","index":1}]}`+"\n\n")
	if got := assembledText(t, a); got != "A1 A2|B1 B2" {
		t.Errorf("assembled %q, want each candidate on its own", got)
	}
}

// A Responses stream assembles its output_text deltas; one that sent none
// gives the completed response's text instead.
func TestResponsesStreamDecoder(t *testing.T) {
	for _, tc := range []struct{ name, stream, want string }{
		{"deltas", "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"DROP \"}\n\n" +
			"event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"TABLE\"}\n\n" +
			"event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"output\":[{\"type\":\"message\",\"content\":[{\"type\":\"output_text\",\"text\":\"DROP " + "TABLE\"}]}]}}\n\n",
			"DROP " + "TABLE"},
		{"completed only", "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"output\":[{\"type\":\"message\",\"content\":[{\"type\":\"output_text\",\"text\":\"DROP " + "TABLE\"}]}]}}\n\n",
			"DROP " + "TABLE"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			a := newSSEAnswer(true, newResponsesEvents)
			readStream(a, tc.stream)
			if got := assembledText(t, a); got != tc.want {
				t.Errorf("assembled %q, want %q", got, tc.want)
			}
		})
	}
}

// The checks get the arguments of a call as the provider sent them, in the start of the
// call, in its parts, or in both, and each call by itself.
func TestStreamedCallsKeepTheirArguments(t *testing.T) {
	for name, tc := range map[string]struct {
		reader func(*streamCapture) nativeEvents
		events []string
		want   string
	}{
		"Messages": {newAnthropicEvents, []string{
			`{"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"t1","name":"a","input":{}}}`,
			`{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\"x\":"}}`,
			`{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"1}"}}`,
			`{"type":"content_block_start","index":2,"content_block":{"type":"tool_use","id":"t2","name":"b","input":{"y":2}}}`,
			`{"type":"message_delta","delta":{"stop_reason":"tool_use"}}`,
		}, `t1 a {"x":1} | t2 b {"y":2}`},
		"Gemini": {newGenAIEvents, []string{
			`{"candidates":[{"content":{"parts":[{"functionCall":{"id":"t1","name":"a","args":{"x":1}}}]}}]}`,
			`{"candidates":[{"content":{"parts":[{"functionCall":{"id":"t2","name":"b","args":{"y":2}}}]},"finishReason":"STOP"}]}`,
		}, `t1 a {"x":1} | t2 b {"y":2}`},
		"Responses": {newResponsesEvents, []string{
			`{"type":"response.output_item.added","item":{"type":"function_call","id":"i1","call_id":"t1","name":"a","arguments":""}}`,
			`{"type":"response.output_item.added","item":{"type":"custom_tool_call","id":"i2","call_id":"t2","name":"b","input":""}}`,
			`{"type":"response.custom_tool_call_input.delta","item_id":"i2","delta":"y = 2"}`,
			`{"type":"response.function_call_arguments.delta","item_id":"i1","delta":"{\"x\":1}"}`,
			`{"type":"response.completed","response":{"output":[{"type":"function_call","id":"i1","call_id":"t1","name":"a","arguments":"{\"x\":1}"},{"type":"custom_tool_call","id":"i2","call_id":"t2","name":"b","input":"y = 2"},{"type":"function_call","id":"i3","call_id":"t3","name":"c","arguments":"{}"}]}}`,
		}, `t1 a {"x":1} | t2 b y = 2 | t3 c {}`},
	} {
		a := newSSEAnswer(true, tc.reader)
		readStream(a, sse(tc.events...))
		resp := &models.ChatCompletionResponse{}
		a.events.end()
		if a.capture.applyTo(resp); !a.complete() || len(resp.Choices) != 1 {
			t.Fatalf("%s: complete %v, choices %+v", name, a.complete(), resp.Choices)
		}
		var got []string
		for _, call := range resp.Choices[0].Message.ToolCalls {
			got = append(got, call.ID+" "+call.Function.Name+" "+call.Function.Arguments)
		}
		if joined := strings.Join(got, " | "); joined != tc.want {
			t.Errorf("%s: %s, want %s", name, joined, tc.want)
		}
	}
}
