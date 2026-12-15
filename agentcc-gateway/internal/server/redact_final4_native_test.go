package server

// Close variants of the native relays' error text, through the real router.
// A relay that keeps "the model's output" byte for byte must decide what the
// model's output is by where a string sits, not by whether the event or body
// looks like an error: JSON data that is not a chunk, an error under a key or
// event name the relay does not check, SSE comment, id: and retry: lines,
// and a 200 body whose keys differ only in case all carry upstream or proxy
// text. A URL credential in that text must not reach the client; every other
// byte, the status and the content type stay as sent, and the model's own
// output (text, tool input, thinking) is relayed byte for byte, a URL in it
// included. The credentials are synthetic.

import (
	"net/http"
	"strings"
	"testing"
)

var rf4nGenAIShapes = []rf2nShape{
	{"data that is a JSON string", rf2nGenAIHead, func(t *testing.T, message string) string {
		return "data: " + reFrameQuote(t, message) + "\n\n"
	}},
	{"data that is an array of strings", rf2nGenAIHead, func(t *testing.T, message string) string {
		return "data: [" + reFrameQuote(t, message) + "]\n\n"
	}},
	{"proxy object without an error key", rf2nGenAIHead, func(t *testing.T, message string) string {
		return "data: {\"detail\":" + reFrameQuote(t, message) + "}\n\n"
	}},
	{"nested error object", rf2nGenAIHead, func(t *testing.T, message string) string {
		return "data: {\"response\":{\"error\":{\"message\":" + reFrameQuote(t, message) + "}}}\n\n"
	}},
	{"comment line before a chunk", rf2nGenAIHead, func(t *testing.T, message string) string {
		return ": proxy " + message + "\ndata: {\"candidates\":[]}\n\n"
	}},
	{"error followed by a null duplicate", rf2nGenAIHead, func(t *testing.T, message string) string {
		return "data: {\"x\":1,\"error\":{\"message\":" + reFrameQuote(t, message) + "},\"error\":null}\n\n"
	}},
	{"chunk with a prompt feedback message", rf2nGenAIHead, func(t *testing.T, message string) string {
		return "data: {\"candidates\":[],\"promptFeedback\":{\"blockReasonMessage\":" + reFrameQuote(t, message) + "}}\n\n"
	}},
}

func TestRedactFinal4NativeGenAIStreamCloseVariants(t *testing.T) {
	rf2nCheckShapes(t, rf4nGenAIShapes, rf2nGenAIRelay)
}

// The model's own output in a GenAI chunk is relayed as sent, a URL in its
// text, tool call arguments and inline data included.
func TestRedactFinal4NativeGenAIStreamAnswerUntouched(t *testing.T) {
	const url = "https://user:SYNTHANSWER@provider.invalid/x?key=SYNTHANSWERKEY"
	for _, chunk := range []string{
		`data: {"candidates":[{"content":{"role":"model","parts":[{"text":"see ` + url + `"}]},"finishReason":"STOP"}],"modelVersion":"gemini-3.7-flash"}` + "\n\n",
		`data: {"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"fetch","args":{"url":"` + url + `","n":2}}}]}}]}` + "\n\n",
		`data: {"candidates":[{"content":{"role":"model","parts":[{"inlineData":{"mimeType":"text/plain","data":"aGk="}}]}}]}` + "\n\n",
	} {
		got := rf2nGenAIRelay(t, rf2nGenAIHead+chunk)
		if got.status != http.StatusOK || !strings.HasPrefix(got.body, rf2nGenAIHead+chunk) {
			t.Errorf("the model's answer was altered: %d\n got %q\nwant prefix %q", got.status, got.body, rf2nGenAIHead+chunk)
		}
	}
}

var rf4nAnthShapes = []rf2nShape{
	{"data-only ping frame with a message", reAnthHead, func(t *testing.T, message string) string {
		return "data: {\"type\":\"ping\",\"message\":" + reFrameQuote(t, message) + "}\n\n"
	}},
	{"error payload under a known event name", reAnthHead, func(t *testing.T, message string) string {
		return "event: message_delta\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":" + reFrameQuote(t, message) + "}}\n\n"
	}},
	{"known event with a stop reason message", reAnthHead, func(t *testing.T, message string) string {
		return "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\",\"note\":" + reFrameQuote(t, message) + "},\"usage\":{\"output_tokens\":1}}\n\n"
	}},
	{"comment line in a known event", reAnthHead, func(t *testing.T, message string) string {
		return "event: content_block_stop\n: upstream failed " + message + "\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n"
	}},
	{"id line in a known event", reAnthHead, func(t *testing.T, message string) string {
		return "event: ping\nid: " + message + "\ndata: {\"type\":\"ping\"}\n\n"
	}},
	{"retry line in a known event", reAnthHead, func(t *testing.T, message string) string {
		return "event: ping\nretry: " + message + "\ndata: {\"type\":\"ping\"}\n\n"
	}},
	{"comment line in message_stop", reAnthHead, func(t *testing.T, message string) string {
		return "event: message_stop\n: upstream failed " + message + "\ndata: {\"type\":\"message_stop\"}\n\n"
	}},
}

func TestRedactFinal4NativeAnthropicStreamCloseVariants(t *testing.T) {
	rf2nCheckShapes(t, rf4nAnthShapes, rf2nAnthRelay)
}

// The model's own output in the stream's events is relayed as sent, a URL
// in it included: text, tool input, partial JSON and thinking.
func TestRedactFinal4NativeAnthropicStreamAnswerUntouched(t *testing.T) {
	const url = "https://user:SYNTHANSWER@provider.invalid/x?key=SYNTHANSWERKEY"
	for _, frame := range []string{
		"event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":1,\"content_block\":{\"type\":\"text\",\"text\":\"" + url + "\"}}\n\n",
		"event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":1,\"content_block\":{\"type\":\"tool_use\",\"id\":\"toolu_1\",\"name\":\"fetch\",\"input\":{\"url\":\"" + url + "\"}}}\n\n",
		"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"input_json_delta\",\"partial_json\":\"{\\\"url\\\": \\\"" + url + "\\\"}\"}}\n\n",
		"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"" + url + "\"}}\n\n",
		"data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"" + url + "\"}}\n\n",
		"event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\",\"stop_sequence\":null},\"usage\":{\"output_tokens\":7}}\n\n",
	} {
		got := rf2nAnthRelay(t, reAnthHead+frame)
		if got.status != http.StatusOK || !strings.HasPrefix(got.body, reAnthHead+frame) {
			t.Errorf("the model's answer was altered: %d\n got %q\nwant prefix %q", got.status, got.body, reAnthHead+frame)
		}
	}
	start := "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-sonnet-5-5\",\"content\":[{\"type\":\"text\",\"text\":\"" + url + "\"}],\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n"
	if got := rf2nAnthRelay(t, start); got.status != http.StatusOK || !strings.HasPrefix(got.body, start) {
		t.Errorf("message_start content was altered: %d\n got %q\nwant prefix %q", got.status, got.body, start)
	}
}

func rf4nAnthMessageShapes() []rf2nShape {
	return []rf2nShape{
		{"error body with case-variant message keys", "", func(t *testing.T, message string) string {
			return "{\"type\":\"error\",\"error\":{\"type\":\"api_error\",\"message\":" + reFrameQuote(t, message) + "},\"TYPE\":\"message\",\"Error\":null}"
		}},
		{"error body with a duplicate message type", "", func(t *testing.T, message string) string {
			return "{\"type\":\"error\",\"error\":{\"type\":\"api_error\",\"message\":" + reFrameQuote(t, message) + "},\"type\":\"message\",\"error\":null}"
		}},
		{"message-typed body with a detail", "", func(t *testing.T, message string) string {
			return "{\"type\":\"message\",\"detail\":" + reFrameQuote(t, message) + "}"
		}},
		{"message with a credential outside its content", "", func(t *testing.T, message string) string {
			return "{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"text\",\"text\":\"hi\"}],\"stop_reason\":\"end_turn\",\"container\":{\"note\":" + reFrameQuote(t, message) + "}}"
		}},
	}
}

func TestRedactFinal4NativeAnthropicNonStreamCloseVariants(t *testing.T) {
	rf2nCheckShapes(t, rf4nAnthMessageShapes(), func(t *testing.T, body string) rf2nRelayed {
		return rf2nAnthNonStream(t, "/v1/messages", body)
	})
}

func TestRedactFinal4NativeAnthropicCountTokensCloseVariants(t *testing.T) {
	shapes := []rf2nShape{
		{"count with a proxy message", "", func(t *testing.T, message string) string {
			return "{\"input_tokens\":0,\"message\":" + reFrameQuote(t, message) + "}"
		}},
		{"null count with an error and case-variant keys", "", func(t *testing.T, message string) string {
			return "{\"input_tokens\":null,\"type\":\"error\",\"error\":{\"message\":" + reFrameQuote(t, message) + "},\"Type\":\"x\",\"ERROR\":null}"
		}},
	}
	rf2nCheckShapes(t, shapes, func(t *testing.T, body string) rf2nRelayed {
		return rf2nAnthNonStream(t, "/v1/messages/count_tokens", body)
	})
}

// A message's content, a URL in it included, and its other fields without a
// credential are relayed byte for byte.
func TestRedactFinal4NativeAnthropicMessageContentUntouched(t *testing.T) {
	const url = "https://user:SYNTHANSWER@provider.invalid/x?key=SYNTHANSWERKEY"
	for _, message := range []string{
		`{"id":"msg_1","type":"message","role":"assistant","model":"claude-sonnet-5-5","content":[{"type":"tool_use","id":"toolu_1","name":"fetch","input":{"url":"` + url + `"}},{"type":"thinking","thinking":"` + url + `","signature":"c2ln"}],"stop_reason":"tool_use","stop_sequence":null,"usage":{"input_tokens":5,"output_tokens":7}}`,
		"{\n  \"type\": \"message\",\n  \"content\": [ {\"type\": \"text\", \"text\": \"" + url + "\"} ],\n  \"stop_reason\": \"end_turn\"\n}",
	} {
		if got := rf2nAnthNonStream(t, "/v1/messages", message); got.status != http.StatusOK || got.body != message {
			t.Errorf("message not relayed as sent: %d\n got %q\nwant %q", got.status, got.body, message)
		}
	}
}
