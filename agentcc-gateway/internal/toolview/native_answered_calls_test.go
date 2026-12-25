package toolview

import "testing"

// Every second request of an agent brings the result of a call. The call before it
// in the same body names its tool, so taking another tool out leaves nothing open. A
// result without such a call, or one that could hide a reference, still keeps the
// request from being filtered.
func TestNativeStripReadsTheResultsOfAnsweredCalls(t *testing.T) {
	const (
		use    = `{"type":"tool_use","id":"c1","name":"keep","input":{"n":"drop"},"caller":{"type":"direct"}}`
		result = `{"type":"tool_result","tool_use_id":"c1","content":"drop"}`
		call   = `{"type":"function_call","call_id":"c1","name":"keep","arguments":"{}"}`
		output = `{"type":"function_call_output","call_id":"c1","output":"drop"}`
	)
	turn := func(role, blocks string) string { return `{"role":"` + role + `","content":[` + blocks + `]}` }
	for _, tc := range []struct {
		name     string
		messages []string
		refuse   bool
	}{
		{"text", []string{turn("assistant", use), turn("user", result)}, false},
		{"with other text", []string{turn("assistant", `{"type":"text","text":"I look.","citations":null},`+use), turn("user", result+`,{"type":"text","text":"and?"}`)}, false},
		{"no content", []string{turn("assistant", use), turn("user", `{"type":"tool_result","tool_use_id":"c1"}`)}, false},
		{"blocks and an error", []string{turn("assistant", use), turn("user", `{"type":"tool_result","tool_use_id":"c1","is_error":true,"content":[{"type":"text","text":"drop"},{"type":"image","source":{"type":"base64","media_type":"image/png","data":"drop"}}]}`)}, false},
		{"two turns", []string{turn("assistant", use), turn("user", result), turn("assistant", `{"type":"tool_use","id":"c2","name":"keep","input":{}}`), turn("user", `{"type":"tool_result","tool_use_id":"c2","content":"x"}`)}, false},
		{"another call", []string{turn("assistant", use), turn("user", `{"type":"tool_result","tool_use_id":"c2","content":"x"}`)}, true},
		{"before its call", []string{turn("user", result), turn("assistant", use)}, true},
		{"the call of the tool that goes", []string{turn("assistant", `{"type":"tool_use","id":"c1","name":"drop","input":{}}`), turn("user", result)}, true},
		{"a call in the result", []string{turn("assistant", use), turn("user", `{"type":"tool_result","tool_use_id":"c1","content":[`+use+`]}`)}, true},
		{"a result in the result", []string{turn("assistant", use), turn("user", `{"type":"tool_result","tool_use_id":"c1","content":[`+result+`]}`)}, true},
		{"a second reference", []string{turn("assistant", use), turn("user", `{"type":"tool_result","tool_use_id":"c1","tool_call_id":"c9","content":"x"}`)}, true},
		{"no id", []string{turn("assistant", `{"type":"tool_use","id":"","name":"keep","input":{}}`), turn("user", `{"type":"tool_result","tool_use_id":"","content":"x"}`)}, true},
	} {
		t.Run("messages/"+tc.name, func(t *testing.T) {
			fields := `"messages":[` + turn("user", `{"type":"text","text":"hi"}`)
			for _, m := range tc.messages {
				fields += "," + m
			}
			assertNonToolStrip(t, true, fields+`]`, tc.refuse)
		})
	}
	for _, tc := range []struct {
		name, items string
		refuse      bool
	}{
		{"text", call + `,` + output, false},
		{"parts", call + `,{"type":"function_call_output","call_id":"c1","output":[{"type":"input_text","text":"drop"}]}`, false},
		{"another call", call + `,{"type":"function_call_output","call_id":"c2","output":"x"}`, true},
		{"before its call", output + `,` + call, true},
		{"the call of the tool that goes", `{"type":"function_call","call_id":"c1","name":"drop","arguments":"{}"},` + output, true},
		{"an unknown part", call + `,{"type":"function_call_output","call_id":"c1","output":[{"type":"later","name":"drop"}]}`, true},
	} {
		t.Run("responses/"+tc.name, func(t *testing.T) {
			assertNonToolStrip(t, false, `"input":[{"role":"user","content":"hi"},`+tc.items+`]`, tc.refuse)
		})
	}
}
