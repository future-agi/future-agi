package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

const forbiddenWord = "AKIA" + "ABCDEFGHIJKLMNOP" // in the form of a key

// answerWordRule blocks an answer that has the forbidden word in its text or in the
// arguments of a call. It does not go by the names of tools.
func answerWordRule(upstream http.HandlerFunc) postBlockSetup {
	return postBlockSetup{upstream: upstream, staticRule: "secret-detection", checks: map[string]guardrails.Guardrail{
		"secret-detection": secrets.New(nil)}}
}

// Pieces of the three native streams.
func messagesStart(block int, name, input string) string {
	return fmt.Sprintf(`{"type":"content_block_start","index":%d,"content_block":{"type":"tool_use","id":"t%s%d","name":%q,"input":%s}}`, block, name, block, name, input)
}

func messagesPart(block int, part string) string {
	return fmt.Sprintf(`{"type":"content_block_delta","index":%d,"delta":{"type":"input_json_delta","partial_json":%q}}`, block, part)
}

func messagesStop(reason string) string {
	return fmt.Sprintf(`{"type":"message_delta","delta":{"stop_reason":%q},"usage":{"output_tokens":9}}`, reason)
}

func genaiCalls(finish string, calls ...string) string {
	parts := make([]string, len(calls))
	for i, call := range calls {
		parts[i] = `{"functionCall":` + call + `}`
	}
	if finish != "" {
		finish = `,"finishReason":"` + finish + `"`
	}
	return `{"candidates":[{"content":{"role":"model","parts":[` + strings.Join(parts, ",") + `]}` + finish + `}]}`
}

func responsesCallItem(place int, name, arguments string) string {
	return fmt.Sprintf(`{"type":"function_call","id":"i%d","call_id":"c%d","name":%q,"arguments":%q}`, place, place, name, arguments)
}

func responsesItem(event string, place int, item string) string {
	return fmt.Sprintf(`{"type":"response.output_item.%s","output_index":%d,"item":%s}`, event, place, item)
}

func responsesPart(place int, part string) string {
	return fmt.Sprintf(`{"type":"response.function_call_arguments.delta","item_id":"i%d","output_index":%d,"delta":%q}`, place, place, part)
}

func responsesEnd(event string, output ...string) string {
	return fmt.Sprintf(`{"type":"response.%s","response":{"id":"r1","object":"response","status":%q,"model":"gpt-4o","error":{"message":"it broke"},"output":[%s]}}`, event, event, strings.Join(output, ","))
}

func many(n int, event func(i int) string) string {
	events := make([]string, n)
	for i := range events {
		events[i] = event(i)
	}
	return sse(events...)
}

// Under a rule that blocks, a stream of a provider's own API is served as it came when
// everything in it could be read and nothing in it is forbidden: also when the call is cut
// off, or when the provider ends the stream with an error. What is forbidden is withheld
// wherever the stream has it.
func TestNativeStreamsAreReadInEveryForm(t *testing.T) {
	const (
		messages, gemini, responses = "way 4", "way 5", "way 6"
		blocked, unread             = "content_blocked", "answer_unavailable"
		begin                       = `{"type":"message_start","message":{"id":"m1","type":"message","role":"assistant","model":"m","content":[],"stop_reason":null,"usage":{"input_tokens":5,"output_tokens":1}}}`
		end                         = `{"type":"message_stop"}`
		tool                        = legacyForbidden
		half                        = `{"id":"r-`
		word                        = `{"id":"` + forbiddenWord + `"}`
		escaped                     = `{"id":"\u0041KIAABCDEFGHIJKLMNOP and mo`
		overloaded                  = "event: error\ndata: " + `{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}` + "\n\n"
		geminiError                 = `{"error":{"code":503,"message":"The model is overloaded.","status":"UNAVAILABLE"}}`
		responsesError              = `{"type":"error","code":"server_error","message":"it broke"}`
	)
	noNewline := func(stream string) string { return strings.TrimRight(stream, "\n") }
	for name, tc := range map[string]struct {
		way, stream  string
		byTool, word string // what the rule on tools and the rule on words answer; "" serves the stream
	}{
		// Messages
		"Messages: cut off":                         {messages, sse(begin, messagesStart(0, "lookup", "{}"), messagesPart(0, half)), "", ""},
		"Messages: cut off, forbidden":              {messages, sse(begin, messagesStart(0, tool, "{}"), messagesPart(0, half)), blocked, ""},
		"Messages: cut off after the word":          {messages, sse(begin, messagesStart(0, "lookup", "{}"), messagesPart(0, word[:len(word)-1])), "", blocked},
		"Messages: cut off after the escaped word":  {messages, sse(begin, messagesStart(0, "lookup", "{}"), messagesPart(0, escaped)), "", blocked},
		"Messages: max_tokens":                      {messages, sse(begin, messagesStart(0, "lookup", "{}"), messagesPart(0, half), messagesStop("max_tokens"), end), "", ""},
		"Messages: max_tokens, the word":            {messages, sse(begin, messagesStart(0, "lookup", "{}"), messagesPart(0, word), messagesStop("max_tokens"), end), "", blocked},
		"Messages: pause_turn":                      {messages, sse(begin, messagesStart(0, "lookup", "{}"), messagesPart(0, "{}"), messagesStop("pause_turn"), end), "", ""},
		"Messages: two calls with one number":       {messages, sse(begin, messagesStart(1, "lookup", "{}"), messagesPart(1, "{}"), messagesStart(1, "find", "{}"), messagesPart(1, "{}"), messagesStop("tool_use"), end), "", ""},
		"Messages: the second of these":             {messages, sse(begin, messagesStart(1, "lookup", "{}"), messagesPart(1, "{}"), messagesStart(1, tool, "{}"), messagesPart(1, word), messagesStop("tool_use"), end), blocked, blocked},
		"Messages: a call in the place of a text":   {messages, sse(begin, `{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}`, messagesStart(0, "lookup", "{}"), messagesPart(0, word[:9]), messagesPart(0, word[9:]), messagesStop("tool_use"), end), "", blocked},
		"Messages: 300 calls":                       {messages, sse(begin) + many(300, func(i int) string { return messagesStart(i, "lookup", `{"n":1}`) }) + sse(messagesStop("tool_use"), end), "", ""},
		"Messages: the last of 300":                 {messages, sse(begin) + many(300, func(i int) string { return messagesStart(i, "lookup", `{"n":1}`) }) + sse(messagesStart(300, tool, word), messagesStop("tool_use"), end), blocked, blocked},
		"Messages: an error after a call":           {messages, sse(begin, messagesStart(0, "lookup", "{}"), messagesPart(0, half)) + overloaded, "", ""},
		"Messages: an error after a forbidden call": {messages, sse(begin, messagesStart(0, tool, "{}"), messagesPart(0, half)) + overloaded, blocked, ""},
		"Messages: no line end at last":             {messages, noNewline(sse(begin, messagesStart(0, tool, word))), blocked, blocked},
		"Messages: parts without a start":           {messages, sse(begin, messagesPart(3, half), messagesStart(3, "lookup", "{}"), messagesPart(3, "{}"), messagesStop("tool_use"), end), blocked, ""},
		"Messages: a tool of the provider's own":    {messages, sse(begin, `{"type":"content_block_start","index":0,"content_block":{"type":"server_tool_use","id":"s1","name":"web_search","input":{}}}`, messagesPart(0, `{"query":"x"}`), messagesStop("end_turn"), end), "", ""},
		"Messages: the word in the start of a text": {messages, sse(begin, `{"type":"content_block_start","index":0,"content_block":{"type":"text","text":"it is `+forbiddenWord+`"}}`, messagesStop("end_turn"), end), "", blocked},
		// Gemini
		"Gemini: cut off":                             {gemini, sse(genaiCalls("", `{"name":"lookup","args":{"id":7}}`)), "", ""},
		"Gemini: cut off, forbidden":                  {gemini, sse(genaiCalls("", `{"name":"`+tool+`","args":{"id":7}}`)), blocked, ""},
		"Gemini: function_call":                       {gemini, strings.Replace(sse(genaiCalls("STOP", `{"name":"`+tool+`","args":`+word+`}`)), "functionCall", "function_call", 1), blocked, blocked},
		"Gemini: MAX_TOKENS":                          {gemini, sse(genaiCalls("MAX_TOKENS", `{"name":"lookup","args":{"id":7}}`)), "", ""},
		"Gemini: SAFETY":                              {gemini, sse(genaiCalls("SAFETY", `{"name":"lookup","args":{"id":7}}`)), "", ""},
		"Gemini: SAFETY, forbidden":                   {gemini, sse(genaiCalls("SAFETY", `{"name":"`+tool+`","args":`+word+`}`)), blocked, blocked},
		"Gemini: 300 calls":                           {gemini, many(300, func(int) string { return genaiCalls("", `{"name":"lookup","args":{"id":7}}`) }) + sse(genaiCalls("STOP")), "", ""},
		"Gemini: an error after a call":               {gemini, sse(genaiCalls("", `{"name":"lookup","args":{"id":7}}`), geminiError), "", ""},
		"Gemini: no line end at last":                 {gemini, noNewline(sse(genaiCalls("STOP", `{"name":"lookup","args":{"id":7}}`))), "", ""},
		"Gemini: no line end at last, forbidden":      {gemini, noNewline(sse(genaiCalls("STOP", `{"name":"`+tool+`","args":`+word+`}`))), blocked, blocked},
		"Gemini: arguments in parts":                  {gemini, sse(genaiCalls("", `{"name":"lookup","willContinue":true}`), genaiCalls("", `{"partialArgs":[{"jsonPath":"$.city","stringValue":"New ","willContinue":true}],"willContinue":true}`), genaiCalls("", `{"partialArgs":[{"jsonPath":"$.city","stringValue":"Delhi"},{"jsonPath":"$.stops[0].n","numberValue":4}],"willContinue":true}`), genaiCalls("", `{}`), genaiCalls("STOP")), "", ""},
		"Gemini: arguments in parts, forbidden":       {gemini, sse(genaiCalls("", `{"name":"`+tool+`","willContinue":true}`), genaiCalls("", `{"partialArgs":[{"jsonPath":"$.stops[0].id","stringValue":"AKIAABCDEF","willContinue":true},{"jsonPath":"$.b","stringValue":"x","willContinue":true}],"willContinue":true}`), genaiCalls("", `{"partialArgs":[{"jsonPath":"$.stops[0].id","stringValue":"GHIJKLMNOP"}]}`), genaiCalls("STOP")), blocked, blocked},
		"Gemini: arguments in parts, cut off":         {gemini, sse(genaiCalls("", `{"name":"lookup","willContinue":true}`), genaiCalls("", `{"partialArgs":[{"jsonPath":"$.id","stringValue":"`+forbiddenWord+`","willContinue":true}],"willContinue":true}`)), "", blocked},
		"Gemini: parts that contradict each other":    {gemini, sse(genaiCalls("STOP", `{"name":"lookup","partialArgs":[{"jsonPath":"$.n","numberValue":4},{"jsonPath":"$.n","numberValue":5}]}`)), unread, unread},
		"Gemini: a second call before the first ends": {gemini, sse(genaiCalls("", `{"name":"lookup","willContinue":true}`), genaiCalls("STOP", `{"name":"`+tool+`","args":`+word+`}`)), blocked, blocked},
		"Gemini: one array":                           {gemini, "[" + genaiCalls("", `{"name":"lookup","args":{"id":7}}`) + ",\r\n" + genaiCalls("STOP") + "]", "", ""},
		"Gemini: one array, forbidden":                {gemini, "[" + genaiCalls("", `{"name":"lookup","args":{"id":7}}`) + ",\r\n" + genaiCalls("STOP", `{"name":"`+tool+`","args":{"id":7}}`) + "]", blocked, ""},
		"Gemini: one array with empty lines":          {gemini, "[\n" + genaiCalls("", `{"name":"lookup","args":{"id":7}}`) + "\n\n,\n\n" + genaiCalls("", `{"name":"`+tool+`","args":{"id":7}}`) + "\n]\n", blocked, ""},
		"Gemini: one array in an event":               {gemini, sse("["+genaiCalls("STOP", `{"name":"`+tool+`","args":`+word+`}`)+"]", "[DONE]"), blocked, blocked},
		"Gemini: one object":                          {gemini, genaiCalls("STOP", `{"name":"`+tool+`","args":{"id":7}}`), blocked, ""},
		"Gemini: an array that is cut off":            {gemini, "[" + genaiCalls("STOP", `{"name":"lookup","args":{"id":7}}`), unread, unread},
		"Gemini: an array of something else":          {gemini, `["` + tool + `"]`, unread, unread},
		"Gemini: no JSON":                             {gemini, "it is " + tool, unread, unread},
		"Gemini: no JSON in an event":                 {gemini, sse("it is " + tool), unread, unread},
		"Gemini: no JSON beside the answer":           {gemini, sse(genaiCalls("STOP", `{"name":"lookup","args":{"id":7}}`), "it is late", "[DONE]"), "", ""},
		// Responses
		"Responses: cut off":                                    {responses, sse(responsesItem("added", 0, responsesCallItem(0, "lookup", "")), responsesPart(0, half)), "", ""},
		"Responses: cut off after the word":                     {responses, sse(responsesItem("added", 0, responsesCallItem(0, "lookup", "")), responsesPart(0, word[:len(word)-2])), "", blocked},
		"Responses: incomplete":                                 {responses, sse(responsesItem("added", 0, responsesCallItem(0, "lookup", "")), responsesPart(0, half), responsesEnd("incomplete", responsesCallItem(0, "lookup", half))), "", ""},
		"Responses: failed after a call":                        {responses, sse(responsesItem("added", 0, responsesCallItem(0, "lookup", "")), responsesPart(0, half), responsesEnd("failed")), "", ""},
		"Responses: failed, a call in its output":               {responses, sse(responsesEnd("failed", responsesCallItem(0, tool, "{}"))), blocked, ""},
		"Responses: an error after a call":                      {responses, sse(responsesItem("added", 0, responsesCallItem(0, "lookup", "")), responsesPart(0, half), responsesError), "", ""},
		"Responses: three calls without ids":                    {responses, strings.NewReplacer(`"id":"i0",`, "", `"id":"i1",`, "", `"id":"i2",`, "", `"item_id":"i0",`, "", `"item_id":"i1",`, "", `"item_id":"i2",`, "").Replace(sse(responsesItem("added", 0, responsesCallItem(0, "lookup", "")), responsesPart(0, "{}"), responsesItem("added", 1, responsesCallItem(1, "find", "")), responsesPart(1, "{}"), responsesItem("added", 2, responsesCallItem(2, "list", "")), responsesPart(2, "{}"), responsesEnd("completed", responsesCallItem(0, "lookup", "{}"), responsesCallItem(1, "find", "{}"), responsesCallItem(2, "list", "{}")))), "", ""},
		"Responses: 300 calls":                                  {responses, many(300, func(i int) string { return responsesItem("done", i, responsesCallItem(i, "lookup", "{}")) }) + sse(responsesEnd("completed")), "", ""},
		"Responses: no line end at last, allowed":               {responses, noNewline(sse(responsesEnd("completed", responsesCallItem(0, "lookup", "{}")))), "", ""},
		"Responses: no line end at last, forbidden":             {responses, noNewline(sse(responsesEnd("completed", responsesCallItem(0, tool, word)))), blocked, blocked},
		"Responses: arguments in the done event":                {responses, sse(responsesItem("added", 0, responsesCallItem(0, "lookup", "")), fmt.Sprintf(`{"type":"response.function_call_arguments.done","item_id":"i0","output_index":0,"arguments":%q}`, word), responsesEnd("completed")), "", blocked},
		"Responses: arguments in the item that is done":         {responses, sse(responsesItem("added", 0, responsesCallItem(0, "lookup", "")), responsesItem("done", 0, responsesCallItem(0, "lookup", word)), responsesEnd("completed")), "", blocked},
		"Responses: arguments in the last event":                {responses, sse(responsesItem("added", 0, responsesCallItem(0, "lookup", "")), responsesEnd("completed", responsesCallItem(0, "lookup", word))), "", blocked},
		"Responses: other arguments in the last event":          {responses, sse(responsesItem("added", 0, responsesCallItem(0, "lookup", "")), responsesPart(0, `{"id":7}`), responsesEnd("completed", responsesCallItem(0, "lookup", word))), "", blocked},
		"Responses: another name in the last event":             {responses, sse(responsesItem("added", 0, responsesCallItem(0, "lookup", "")), responsesPart(0, `{}`), responsesEnd("completed", responsesCallItem(0, tool, `{}`))), blocked, ""},
		"Responses: arguments that are an object":               {responses, sse(responsesEnd("completed", `{"type":"function_call","id":"i0","call_id":"c0","name":"lookup","arguments":`+word+`}`)), "", blocked},
		"Responses: a call that is only done":                   {responses, sse(responsesItem("done", 0, responsesCallItem(0, tool, word)), responsesEnd("completed")), blocked, blocked},
		"Responses: beside a tool search":                       {responses, sse(responsesEnd("completed", `{"type":"tool_search_call","id":"s1","execution":"server","arguments":{"query":"x"}}`, responsesCallItem(1, tool, word))), blocked, blocked},
		"Responses: a shell command":                            {responses, sse(responsesEnd("completed", `{"type":"shell_call","id":"s1","call_id":"c1","action":{"commands":["ls","echo `+forbiddenWord+`"]},"environment":{"type":"local"}}`)), "", blocked},
		"Responses: a shell command in parts, cut off":          {responses, sse(responsesItem("added", 0, `{"type":"shell_call","id":"s1","call_id":"c1","action":{"commands":[]}}`), `{"type":"response.shell_call_command.added","output_index":0,"command_index":0,"command":"echo "}`, `{"type":"response.shell_call_command.delta","output_index":0,"command_index":0,"delta":"AKIAABCDEF"}`, `{"type":"response.shell_call_command.delta","output_index":0,"command_index":0,"delta":"GHIJKLMNOP"}`), "", blocked},
		"Responses: a shell command in one part, cut off":       {responses, sse(responsesItem("added", 0, `{"type":"shell_call","id":"s1","call_id":"c1","action":{"commands":[]}}`), `{"type":"response.shell_call_command.added","output_index":0,"command_index":0,"command":"echo `+forbiddenWord+`"}`), "", blocked},
		"Responses: a shell command that is only done, cut off": {responses, sse(responsesItem("added", 0, `{"type":"shell_call","id":"s1","call_id":"c1","action":{"commands":[]}}`), `{"type":"response.shell_call_command.done","output_index":0,"command_index":0,"command":"echo `+forbiddenWord+`"}`), "", blocked},
		"Responses: a shell of the provider's own":              {responses, sse(responsesEnd("completed", `{"type":"shell_call","id":"s1","call_id":"c1","action":{"commands":["ls"]},"environment":{"type":"container_reference","container_id":"x"}}`)), "", ""},
		"Responses: a local shell command":                      {responses, sse(responsesItem("done", 0, `{"type":"local_shell_call","id":"s1","call_id":"c1","action":{"type":"exec","command":["echo","`+forbiddenWord+`"],"env":{}}}`)), "", blocked},
		"Responses: a patch":                                    {responses, sse(responsesItem("done", 0, `{"type":"apply_patch_call","id":"p1","call_id":"c1","operation":{"type":"update_file","path":"a","diff":"+`+forbiddenWord+`"}}`)), "", blocked},
		"Responses: a patch in parts, cut off":                  {responses, sse(responsesItem("added", 0, `{"type":"apply_patch_call","id":"p1","call_id":"c1","operation":{"type":"create_file","path":"a","diff":""}}`), `{"type":"response.apply_patch_call_operation_diff.delta","item_id":"p1","output_index":0,"delta":"+AKIAABCDEF"}`, `{"type":"response.apply_patch_call_operation_diff.delta","item_id":"p1","output_index":0,"delta":"GHIJKLMNOP"}`), "", blocked},
		"Responses: a patch that is only done, cut off":         {responses, sse(responsesItem("added", 0, `{"type":"apply_patch_call","id":"p1","call_id":"c1","operation":{"type":"create_file","path":"a","diff":""}}`), `{"type":"response.apply_patch_call_operation_diff.done","item_id":"p1","output_index":0,"diff":"+`+forbiddenWord+`"}`), "", blocked},
		"Responses: a text to type":                             {responses, sse(responsesEnd("completed", `{"type":"computer_call","id":"u1","call_id":"c1","action":null,"actions":[{"type":"click","x":1,"y":2},{"type":"type","text":"`+forbiddenWord+`"}]}`)), "", blocked},
		"Responses: a call that is to be approved":              {responses, sse(responsesEnd("completed", `{"type":"mcp_approval_request","id":"m1","server_label":"docs","name":"`+tool+`","arguments":"{\"id\":\"`+forbiddenWord+`\"}"}`)), blocked, blocked},
		"Responses: a tool search of the caller's":              {responses, sse(responsesEnd("completed", `{"type":"tool_search_call","id":"s1","call_id":"c1","execution":"client","arguments":{"query":"`+forbiddenWord+`"}}`)), "", blocked},
		"Responses: a tool search alone":                        {responses, sse(responsesEnd("completed", `{"type":"tool_search_call","id":"s1","execution":"server","arguments":{"query":"x"}}`)), "", ""},
		"Responses: a part before another call":                 {responses, sse(`{"type":"response.function_call_arguments.delta","item_id":"i9","delta":"{}"}`, responsesItem("added", 0, responsesCallItem(0, "lookup", "{}")), responsesEnd("completed", responsesCallItem(0, "lookup", "{}"))), blocked, ""},
		"Responses: a part before its own call":                 {responses, sse(responsesPart(0, `{"id":`), responsesItem("added", 0, responsesCallItem(0, "lookup", "")), responsesPart(0, `7}`), responsesEnd("completed", responsesCallItem(0, "lookup", `{"id":7}`))), "", ""},
		"Responses: an output that is no list":                  {responses, sse(`{"type":"response.completed","response":{"id":"r1","output":"` + tool + `"}}`), unread, unread},
	} {
		var route streamedCall
		for _, r := range streamedCalls {
			if r.name == tc.way {
				route = r
			}
		}
		for rule, want := range map[string]string{"tool": tc.byTool, "word": tc.word} {
			t.Run(name+"/"+rule, func(t *testing.T) {
				t.Parallel()
				upstream := func(w http.ResponseWriter, r *http.Request) {
					if r.Method == http.MethodPost {
						w.Header().Set("Content-Type", "text/event-stream")
						fmt.Fprint(w, tc.stream)
					}
				}
				setup := answerToolRule(upstream)
				if rule == "word" {
					setup = answerWordRule(upstream)
				}
				g := newPostBlockGateway(t, setup)
				_, body := g.do(t, route.path, route.body)
				if want == "" {
					if !strings.HasPrefix(body, tc.stream) || strings.Contains(body, "guardrail") {
						t.Errorf("want the provider's stream; got %.900s", body)
					}
					return
				}
				if strings.Contains(body, tool) || strings.Contains(body, "functionCall") || strings.Contains(body, "arguments") || strings.Contains(body, "tool_use") || !strings.Contains(body, want) {
					t.Errorf("want only %s; got %.900s", want, body)
				}
				assertBlockLogged(t, g.entry(t), "")
			})
		}
	}
}

// A text that the provider sends as one JSON array in place of events is checked as a
// whole: across its chunks, and before any of it goes out.
func TestATextInOneArrayIsChecked(t *testing.T) {
	array := func(texts ...string) string {
		chunks := make([]string, len(texts))
		for i, text := range texts {
			chunks[i] = fmt.Sprintf(`{"candidates":[{"content":{"role":"model","parts":[{"text":%q}]}}]}`, text)
		}
		return "[" + strings.Join(chunks, "\n,\r\n") + "]"
	}
	for name, tc := range map[string]struct {
		stream  string
		blocked bool
	}{
		"allowed":                 {array(heldCleanDeltas...), false},
		"forbidden":               {array(heldLeakDeltas...), true},
		"forbidden in two chunks": {array("You can run DROP ", "TABLE users;"), true},
	} {
		t.Run(name, func(t *testing.T) {
			g := newPostBlockGateway(t, postBlockSetup{staticRule: leakageCheck, upstream: func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodPost {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, tc.stream)
				}
			}})
			_, body := g.do(t, "/v1beta/models/"+postBlockGemini+":streamGenerateContent", genaiBody())
			if !tc.blocked {
				if !strings.HasPrefix(body, tc.stream) || !strings.Contains(body, "ended before completing") {
					t.Errorf("want the provider's array followed by incomplete-stream error; got %.900s", body)
				}
				return
			}
			if !strings.Contains(body, "content_blocked") {
				t.Errorf("want content_blocked; got %.900s", body)
			}
			assertNoAnswerReachedTheClient(t, body)
		})
	}
}

// An answer that nobody could read, and then the provider's own error: the client gets
// that error, not the refusal of a rule, and nothing of the answer. The log says so too.
func TestTheProvidersErrorAfterAnUnreadAnswer(t *testing.T) {
	const contradiction = `{"name":"lookup","partialArgs":[{"jsonPath":"$.n","numberValue":4},{"jsonPath":"$.n","numberValue":5}]}`
	for way, tc := range map[string]struct{ stream, want string }{
		"way 4": {sse(`{"type":"message_start","message":{"id":"m1","type":"message","role":"assistant","model":"m","content":[]}}`) +
			"data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"" + strings.Repeat("x", maxHeldStreamBytes) + "\"}}\n\n" +
			"event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}\n\n",
			"event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}\n\n"},
		"way 5": {sse(genaiCalls("", contradiction), `{"error":{"code":503,"message":"The model is overloaded.","status":"UNAVAILABLE"}}`),
			sse(`{"error":{"code":503,"message":"The model is overloaded.","status":"UNAVAILABLE"}}`)},
		"way 6": {sse(`{"type":"response.failed","response":{"id":"r1","status":"failed","error":{"code":"server_error","message":"it broke"},"output":"lookup"}}`), "it broke"},
	} {
		t.Run(way, func(t *testing.T) {
			g := newPostBlockGateway(t, answerToolRule(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodPost {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, tc.stream)
				}
			}))
			g.clientLimit = time.Minute // a busy machine needs more than 5 s for way 4
			for _, route := range streamedCalls {
				if route.name != way {
					continue
				}
				_, body := g.do(t, route.path, route.body)
				if !strings.Contains(body, tc.want) || strings.Contains(body, "guardrail") || strings.Contains(body, "lookup") || len(body) > 1000 {
					t.Errorf("want the provider's error alone; got %d bytes: %.700s", len(body), body)
				}
			}
			if e := g.entry(t); e["status_code"] != float64(http.StatusBadGateway) {
				t.Errorf("the log has status %v, want 502", e["status_code"])
			}
		})
	}
}

// The log and the checks read the same reason for an answer with calls as they do when it
// is not streamed, and the arguments of Gemini's calls in one piece.
func TestNativeStreamsSayThatTheyMakeCalls(t *testing.T) {
	for name, tc := range map[string]struct {
		reader            func(*streamCapture) nativeEvents
		stream            string
		finish, arguments string
	}{
		"Gemini": {newGenAIEvents, sse(genaiCalls("", `{"name":"a","args":{"x":1},"willContinue":true}`), genaiCalls("", `{"partialArgs":[{"jsonPath":"$.city","stringValue":"New "},{"jsonPath":"$['a b'][0]","boolValue":true}],"willContinue":true}`),
			genaiCalls("STOP", `{"partialArgs":[{"jsonPath":"$.city","stringValue":"<Delhi>"},{"jsonPath":"$.none","nullValue":"NULL_VALUE"}]}`)), "tool_calls", `{"a b":[true],"city":"New <Delhi>","none":null,"x":1}`},
		"Gemini, no call":       {newGenAIEvents, sse(`{"candidates":[{"content":{"parts":[{"text":"hi"}]},"finishReason":"STOP"}]}`), "stop", ""},
		"Gemini, cut":           {newGenAIEvents, sse(genaiCalls("MAX_TOKENS", `{"name":"a","args":{}}`)), "length", "{}"},
		"Responses":             {newResponsesEvents, sse(responsesEnd("completed", responsesCallItem(0, "a", "{}"))), "tool_calls", "{}"},
		"Responses, cut":        {newResponsesEvents, sse(responsesItem("added", 0, responsesCallItem(0, "a", "")), responsesPart(0, `{"x":"y`), responsesEnd("incomplete", responsesCallItem(0, "a", `{"x":"yz`))), "length", `{"x":"yz"}`},
		"Responses, never done": {newResponsesEvents, sse(responsesItem("added", 0, shellItem("s", "", "ls")), responsesEnd("completed")), "tool_calls", `{"commands":["ls"],"timeout_ms":null}`},
	} {
		a := newSSEAnswer(true, tc.reader)
		readStream(a, tc.stream)
		rc := &models.RequestContext{Metadata: map[string]string{}}
		a.giveTo(t.Context(), rc)
		choice := rc.Response.Choices[0]
		arguments := ""
		if calls := choice.Message.ToolCalls; len(calls) == 1 {
			var whole any
			if err := json.Unmarshal([]byte(calls[0].Function.Arguments), &whole); err != nil {
				t.Errorf("%s: %q: %v", name, calls[0].Function.Arguments, err)
			}
			sorted, _ := json.Marshal(whole)
			arguments = strings.NewReplacer(`\u003c`, "<", `\u003e`, ">").Replace(string(sorted))
		}
		if choice.FinishReason != tc.finish || arguments != tc.arguments || !a.complete() {
			t.Errorf("%s: %s %s, complete %t; want %s %s", name, choice.FinishReason, arguments, a.complete(), tc.finish, tc.arguments)
		}
	}
}

// Arguments that are cut off anywhere are JSON again, with every text that came.
func TestClosedJSONKeepsWhatCame(t *testing.T) {
	const whole = ` {"a": "x\u00e9\\ \"q\" \n", "list": [1, -2.5e+3, {"b": true}, "z"], "n": null, "c": {"d": []}, "e": "end"} `
	for cut := 2; cut <= len(whole); cut++ {
		closed := closedJSON(whole[:cut])
		if !json.Valid([]byte(closed)) {
			t.Errorf("cut after %q: %s", whole[:cut], closed)
		}
		if text := whole[:min(cut, 8)]; !strings.HasPrefix(closed, strings.TrimRight(text, `:" `)) {
			t.Errorf("cut after %q: %s has lost the beginning", whole[:cut], closed)
		}
	}
	for cut, want := range map[string]string{
		`{"card":4111111111111111`: `{"card":4111111111111111}`, `{"q":"ab\u00`: `{"q":"ab"}`, `{"q":"ab\`: `{"q":"ab"}`, `{"q":"ab\\`: `{"q":"ab\\"}`, `{"q":tru`: `{"q":null}`, `{"q"`: `{"q":null}`, `{"q":[1,`: `{"q":[1,null]}`,
		`free { text`: `free { text`, `{ code() }`: `{ code() }`, `{"a":1}]`: `{"a":1}]`, ``: ``, `[1,`: `[1,`,
	} {
		if got := closedJSON(cut); got != want {
			t.Errorf("%s: %s, want %s", cut, got, want)
		}
	}
}

// A held answer can have many calls. Each takes as long as the one before, and beyond a
// bound that no answer comes near they are not read.
func TestManyCallsOfAHeldAnswerAreRead(t *testing.T) {
	for calls, whole := range map[int]bool{maxHeldStreamTools: true, maxHeldStreamTools + 1: false} {
		a := newSSEAnswer(true, newAnthropicEvents)
		a.holdAll(new(models.RequestContext), new(heldMemory))
		start := time.Now()
		for i := range calls {
			a.events.read([]byte(messagesStart(i, "f", "{}")))
		}
		if a.complete() != whole || time.Since(start) > 20*time.Second {
			t.Errorf("%d calls: read whole %t, want %t, in %v", calls, a.complete(), whole, time.Since(start))
		}
	}
}

// A command that a stream carries for the caller to run goes out as the model wrote it,
// also with an address that holds a password, like the arguments of a function.
func TestACommandForTheCallerGoesOutUnchanged(t *testing.T) {
	const command = `"git clone https://user:pass@example.com/a.git"`
	for _, data := range []string{
		`{"type":"response.function_call_arguments.delta","output_index":0,"delta":` + command + `}`,
		`{"type":"response.shell_call_command.added","output_index":0,"command_index":0,"command":` + command + `}`,
		`{"type":"response.shell_call_command.delta","output_index":0,"command_index":0,"delta":` + command + `}`,
		`{"type":"response.shell_call_command.done","output_index":0,"command_index":0,"command":` + command + `}`,
		`{"type":"response.shell_call_output_content.done","output_index":0,"output":[{"stdout":` + command + `}]}`,
		`{"type":"response.apply_patch_call_operation_diff.delta","output_index":0,"delta":` + command + `}`,
		`{"type":"response.apply_patch_call_operation_diff.done","output_index":0,"diff":` + command + `}`,
	} {
		event, err := streaming.NewEventReader(strings.NewReader("data: " + data + "\n\n")).Next()
		if err != nil {
			t.Fatal(err)
		}
		if !responsesAPIEvent(event) {
			t.Errorf("would be changed: %s", data)
		}
	}
}
