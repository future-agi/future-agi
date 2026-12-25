package requestview

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
)

// Every field that a view reads is sent once, and as the view reads it: each
// member of each object of the bodies is written again beside itself, under the
// same key and under another spelling, and also under the other spelling alone.
// A field that a view reads and its shape does not name fails here.
func TestOneKeyKeepsWhatTheViewReads(t *testing.T) {
	const items = `{"instructions":"s","input":[
		{"type":"message","role":"user","content":[{"type":"input_text","text":"s"},{"type":"refusal","refusal":"s"},{"type":"input_image","image_url":"u","text":"s"},{"type":"input_file","file_id":"f","text":"s"},{"type":"input_audio","text":"s"},{"type":"new_part","title":"s","lines":["s"],"refusal":"s","more":{"text":{"value":"s","n":{"value":"s"}}}}]},
		{"role":"user","content":"s"},
		{"type":"function_call","call_id":"c1","name":"f","arguments":"s"},{"type":"function_call_output","call_id":"c1","output":"s"},
		{"type":"custom_tool_call","call_id":"c2","name":"g","input":"s"},{"type":"custom_tool_call_output","call_id":"c2","output":[{"type":"input_text","text":"s"}]},
		{"type":"mcp_call","id":"m","name":"h","arguments":"{}","output":{"content":[{"type":"text","text":"s"}]},"error":{"content":[{"text":"s"}]}},
		{"type":"shell_call","call_id":"c3","action":{"commands":["s"]}},{"type":"shell_call_output","call_id":"c3","output":[{"stdout":"s","stderr":"s"}]},
		{"type":"apply_patch_call","call_id":"c4","operation":{"type":"update_file","diff":"s"}},{"type":"apply_patch_call_output","call_id":"c4","output":"s"},
		{"type":"code_interpreter_call","id":"i","code":"s","outputs":[{"type":"logs","logs":"s"}]},
		{"type":"file_search_call","id":"q","results":[{"text":"s"}]},{"type":"computer_call","id":"w","action":{"type":"type","text":"s"}},
		{"type":"new_item","text":"s","refusal":"s","title":"s","stdout":"s","stderr":"s","logs":"s","lines":"s","content":"s","output":"s","payload":{"text":"s"}}],
		"prompt":{"id":"p","variables":{"a":"s","b":{"type":"input_text","text":"s"}}},
		"tools":[{"type":"function","name":"s","description":"s","parameters":{}},{"type":"function","function":{"name":"s","description":"s"}},{"type":"mcp","server_label":"s"}]}`
	const message = `{"role":"user","content":[{"type":"text","text":"s"},{"type":"image_url","image_url":{"url":"u"},"text":"s"},{"type":"image_file","text":"s"},{"type":"refusal","refusal":"s"},{"type":"new","title":"s","text":{"value":"s"}}]}`
	const more = `"instructions":"s","additional_instructions":"s","additional_messages":[` + message + `],"tools":[{"type":"function","function":{"name":"s","description":"s"}}]`
	for _, tc := range []struct {
		name   string
		oneKey func([]byte) []byte
		view   func([]byte) *View
		body   string
	}{
		{"responses", ResponsesOneKey, Responses, items},
		{"responses, one text", ResponsesOneKey, Responses, `{"input":"s"}`},
		{"assistant", AssistantsOneKey, Assistant, `{` + more + `}`},
		{"thread", AssistantsOneKey, Thread, `{"messages":[` + message + `,{"role":"assistant","content":"s"}]}`},
		{"message", AssistantsOneKey, ThreadMessage, message},
		{"run", AssistantsOneKey, Run, `{` + more + `}`},
		{"thread and run", AssistantsOneKey, ThreadAndRun, `{` + more + `,"thread":{"messages":[` + message + `]}}`},
		{"tool outputs", AssistantsOneKey, ToolOutputs, `{"tool_outputs":[{"tool_call_id":"c","output":"s"}]}`},
		{"search", AssistantsOneKey, VectorStoreSearch, `{"query":["s","s"]}`},
	} {
		read := func(body string) string {
			chat, reason := tc.view([]byte(body)).ChatRequest(context.Background())
			if chat == nil {
				return "unread: " + reason
			}
			out, _ := json.Marshal(chat)
			return string(out)
		}
		if got := read(tc.body); strings.HasPrefix(got, "unread") {
			t.Fatalf("%s: %s", tc.name, got)
		}
		tried := 0
		for _, m := range membersOf([]byte(tc.body), 0) {
			key, value := tc.body[m.start:m.keyEnd], tc.body[m.keyEnd+1:m.end]
			marked, other := strings.ReplaceAll(value, `"s"`, `"MARK"`), strings.ToUpper(key)
			if marked == value || !strings.Contains(read(tc.body[:m.start]+key+":"+marked+tc.body[m.end:]), "MARK") {
				continue // the view reads no text here
			}
			tried++
			for _, member := range []string{
				key + ":" + marked + "," + key + ":" + value,
				key + ":" + value + "," + key + ":" + marked,
				key + ":" + value + "," + other + ":" + marked,
				other + ":" + marked + "," + key + ":" + value,
				other + ":" + marked,
			} {
				sent := string(tc.oneKey([]byte(tc.body[:m.start] + member + tc.body[m.end:])))
				if got := read(sent); strings.Contains(sent, "MARK") && !strings.Contains(got, "MARK") {
					t.Errorf("%s: %.200s is sent, but not read (%.60s)", tc.name, member, got)
				}
			}
		}
		if tried == 0 {
			t.Errorf("%s: no field tried", tc.name)
		}
	}
}

type jsonMember struct{ start, keyEnd, end int }

// membersOf is where each member of each object of body is.
func membersOf(body []byte, at int) []jsonMember {
	var out []jsonMember
	dec := json.NewDecoder(strings.NewReader(string(body)))
	open, _ := dec.Token()
	for dec.More() {
		m := jsonMember{}
		if open == json.Delim('{') {
			key, _ := dec.Token()
			m.keyEnd = at + int(dec.InputOffset())
			m.start = m.keyEnd - len(key.(string)) - 2
		}
		var value json.RawMessage
		if dec.Decode(&value) != nil {
			panic("test body is not JSON")
		}
		m.end = at + int(dec.InputOffset())
		if open == json.Delim('{') {
			out = append(out, m)
		}
		if value[0] == '{' || value[0] == '[' {
			out = append(out, membersOf(value, m.end-len(value))...)
		}
	}
	return out
}
