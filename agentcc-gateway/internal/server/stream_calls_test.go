package server

import (
	"fmt"
	"net/http"
	"strings"
	"testing"
)

// streamedCall is a stream of each way in, in which the model calls tool with
// arguments, after some text or without any. cut leaves out everything behind the
// first half of the arguments.
type streamedCall struct {
	name, path, body string
	events           func(text bool, tool, arguments string, cut bool) string
}

func sse(events ...string) string {
	var b strings.Builder
	for _, event := range events {
		if event != "" {
			b.WriteString("data: " + event + "\n\n")
		}
	}
	return b.String()
}

func onlyIf(ok bool, event string) string {
	if ok {
		return event
	}
	return ""
}

func chatCallEvents(text bool, tool, arguments string, cut bool) string {
	chunk := func(delta, finish string) string {
		return `{"id":"c1","object":"chat.completion.chunk","created":1760000000,"model":"gpt-4o","choices":[{"index":0,"delta":{` + delta + `}` + finish + `}]}`
	}
	half := len(arguments) / 2
	return sse(chunk(`"role":"assistant"`, ""), onlyIf(text, chunk(`"content":"One moment."`, "")),
		chunk(fmt.Sprintf(`"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":%q,"arguments":""}}]`, tool), ""),
		chunk(fmt.Sprintf(`"tool_calls":[{"index":0,"function":{"arguments":%q}}]`, arguments[:half]), ""),
		onlyIf(!cut, chunk(fmt.Sprintf(`"tool_calls":[{"index":0,"function":{"arguments":%q}}]`, arguments[half:]), "")),
		onlyIf(!cut, chunk("", `,"finish_reason":"tool_calls"`)), onlyIf(!cut, "[DONE]"))
}

var streamedCalls = []streamedCall{
	{"way 1", "/v1/chat/completions", `{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hello"}]}`, chatCallEvents},
	{"way 2", "/v1/messages", `{"model":"gpt-4o","max_tokens":64,"stream":true,"messages":[{"role":"user","content":"hello"}]}`, chatCallEvents},
	{"way 3", "/v1beta/models/gpt-4o:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`, chatCallEvents},
	{"way 4", "/v1/messages", `{"model":"` + postBlockClaude + `","max_tokens":64,"stream":true,"messages":[{"role":"user","content":"hello"}]}`,
		func(text bool, tool, arguments string, cut bool) string {
			half := len(arguments) / 2
			return sse(`{"type":"message_start","message":{"id":"m1","type":"message","role":"assistant","model":"`+postBlockClaude+`","content":[],"stop_reason":null,"usage":{"input_tokens":5,"output_tokens":1}}}`,
				onlyIf(text, `{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}`),
				onlyIf(text, `{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"One moment."}}`),
				onlyIf(text, `{"type":"content_block_stop","index":0}`),
				fmt.Sprintf(`{"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"t1","name":%q,"input":{}}}`, tool),
				fmt.Sprintf(`{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":%q}}`, arguments[:half]),
				onlyIf(!cut, fmt.Sprintf(`{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":%q}}`, arguments[half:])),
				onlyIf(!cut, `{"type":"content_block_stop","index":1}`),
				onlyIf(!cut, `{"type":"message_delta","delta":{"stop_reason":"tool_use","stop_sequence":null},"usage":{"output_tokens":9}}`),
				onlyIf(!cut, `{"type":"message_stop"}`))
		}},
	{"way 5", "/v1beta/models/" + postBlockGemini + ":streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`,
		func(text bool, tool, arguments string, cut bool) string {
			return sse(onlyIf(text, `{"candidates":[{"content":{"role":"model","parts":[{"text":"One moment."}]}}]}`),
				fmt.Sprintf(`{"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":%q,"args":%s}}]}}]}`, tool, arguments),
				onlyIf(!cut, `{"candidates":[{"content":{"role":"model","parts":[]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":9,"totalTokenCount":14}}`))
		}},
	{"way 6", "/v1/responses", `{"model":"gpt-4o","stream":true,"input":"hello"}`,
		func(text bool, tool, arguments string, cut bool) string {
			half := len(arguments) / 2
			item := func(arguments, status string) string {
				return fmt.Sprintf(`{"type":"function_call","id":"i1","call_id":"c1","status":%q,"name":%q,"arguments":%q}`, status, tool, arguments)
			}
			return sse(`{"type":"response.created","response":{"id":"r1","object":"response","status":"in_progress","model":"gpt-4o","output":[]}}`,
				onlyIf(text, `{"type":"response.output_text.delta","item_id":"m1","output_index":0,"content_index":0,"delta":"One moment."}`),
				`{"type":"response.output_item.added","output_index":1,"item":`+item("", "in_progress")+`}`,
				fmt.Sprintf(`{"type":"response.function_call_arguments.delta","item_id":"i1","output_index":1,"delta":%q}`, arguments[:half]),
				onlyIf(!cut, fmt.Sprintf(`{"type":"response.function_call_arguments.delta","item_id":"i1","output_index":1,"delta":%q}`, arguments[half:])),
				onlyIf(!cut, `{"type":"response.output_item.done","output_index":1,"item":`+item(arguments, "completed")+`}`),
				onlyIf(!cut, `{"type":"response.completed","response":{"id":"r1","object":"response","status":"completed","model":"gpt-4o","output":[`+item(arguments, "completed")+`],"usage":{"input_tokens":5,"output_tokens":9,"total_tokens":14}}}`))
		}},
}

// A rule on the answer reads a call in a stream on each way in: the call of a
// forbidden tool does not reach the client, and an allowed one does. A call that is cut
// off is read as far as it came where the provider's own events go to the client. On the
// first three ways the parts of a name can still be on their way, so it is refused.
func TestAnswerCheck_ACallInAStreamIsReadOnEachWayIn(t *testing.T) {
	for _, route := range streamedCalls {
		for _, text := range []bool{true, false} {
			for _, tool := range []string{"lookup", legacyForbidden} {
				for _, cut := range []bool{false, true} {
					t.Run(fmt.Sprintf("%s/text %t/%s/cut %t", route.name, text, tool, cut), func(t *testing.T) {
						g := newPostBlockGateway(t, answerToolRule(func(w http.ResponseWriter, r *http.Request) {
							if r.Method == http.MethodPost {
								w.Header().Set("Content-Type", "text/event-stream")
								fmt.Fprint(w, route.events(text, tool, `{"id":"r-7"}`, cut))
							}
						}))
						code, body := g.do(t, route.path, route.body)
						served := strings.Contains(body, tool)
						if want := tool == "lookup" && (!cut || route.name > "way 3"); served != want {
							t.Errorf("status %d, the client got the call: %t, want %t; body %.700s", code, served, want, body)
						}
					})
				}
			}
		}
	}
}

// Forms that a provider can choose: a custom tool's call, a call that only the last
// event has, a tool that the provider runs itself, two calls, and parts of a call whose
// start was never sent.
func TestAnswerCheck_FormsOfACallInAStream(t *testing.T) {
	route := map[string]streamedCall{}
	for _, r := range streamedCalls {
		route[r.name] = r
	}
	block := func(index int, content string) string {
		return fmt.Sprintf(`{"type":"content_block_start","index":%d,"content_block":%s}`, index, content)
	}
	input := func(index int, part string) string {
		return fmt.Sprintf(`{"type":"content_block_delta","index":%d,"delta":{"type":"input_json_delta","partial_json":%q}}`, index, part)
	}
	const (
		start  = `{"type":"message_start","message":{"id":"m1","type":"message","role":"assistant","model":"m","content":[],"stop_reason":null,"usage":{"input_tokens":5,"output_tokens":1}}}`
		stop   = `{"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":9}}`
		end    = `{"type":"message_stop"}`
		final  = `{"type":"response.completed","response":{"id":"r1","object":"response","status":"completed","model":"gpt-4o","output":[%s],"usage":{"input_tokens":5,"output_tokens":9,"total_tokens":14}}}`
		custom = `{"type":"custom_tool_call","id":"i1","call_id":"c1","name":"delete_all","input":"rows()"}`
	)
	for name, tc := range map[string]struct {
		route, events, want string
	}{
		"a tool that the provider runs itself is served": {"way 4",
			sse(start, block(0, `{"type":"server_tool_use","id":"s1","name":"web_search","input":{}}`), input(0, `{"query":"x"}`), block(1, `{"type":"tool_use","id":"t1","name":"lookup","input":{}}`), input(1, "{}"), stop, end), ""},
		"the second of two calls": {"way 4",
			sse(start, block(0, `{"type":"tool_use","id":"t1","name":"lookup","input":{}}`), input(0, "{}"), block(1, `{"type":"tool_use","id":"t2","name":"delete_all","input":{}}`), input(1, "{}"), stop, end), "content_blocked"},
		"a call whole in its start": {"way 4",
			sse(start, block(0, `{"type":"tool_use","id":"t1","name":"delete_all","input":{"all":true}}`), stop, end), "content_blocked"},
		"parts without a start": {"way 4",
			sse(start, input(3, `{"id":7}`), stop, end), "content_blocked"},
		"the call of a custom tool": {"way 6",
			sse(`{"type":"response.output_item.added","output_index":0,"item":{"type":"custom_tool_call","id":"i1","call_id":"c1","name":"delete_all","input":""}}`,
				`{"type":"response.custom_tool_call_input.delta","item_id":"i1","delta":"rows()"}`, fmt.Sprintf(final, custom)), "content_blocked"},
		"a call only in the last event": {"way 6", sse(fmt.Sprintf(final, custom)), "content_blocked"},
		"arguments without a start": {"way 6",
			sse(`{"type":"response.function_call_arguments.delta","item_id":"i9","delta":"{}"}`, fmt.Sprintf(final, "")), "content_blocked"},
		"a call beside a second candidate's": {"way 5",
			sse(`{"candidates":[{"index":0,"content":{"parts":[{"functionCall":{"name":"lookup","args":{}}}]},"finishReason":"STOP"},{"index":1,"content":{"parts":[{"functionCall":{"name":"delete_all","args":{}}}]},"finishReason":"STOP"}]}`), "content_blocked"},
	} {
		t.Run(name, func(t *testing.T) {
			g := newPostBlockGateway(t, answerToolRule(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodPost {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, tc.events)
				}
			}))
			code, body := g.do(t, route[tc.route].path, route[tc.route].body)
			if tc.want == "" {
				if !strings.Contains(body, `"lookup"`) {
					t.Errorf("status %d, body %s; want the stream served", code, body)
				}
				return
			}
			if strings.Contains(body, "delete_all") || strings.Contains(body, "partial_json") || strings.Contains(body, "arguments.delta") {
				t.Errorf("the client got the call: %s", body)
			}
			if !strings.Contains(body, tc.want) {
				t.Errorf("body %s, want %s", body, tc.want)
			}
			assertBlockLogged(t, g.entry(t), "")
		})
	}
}
