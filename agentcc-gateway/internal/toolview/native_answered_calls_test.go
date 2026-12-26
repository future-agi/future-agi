package toolview

import (
	"context"
	"strings"
	"testing"
)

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
		{"the names of found tools", []string{turn("assistant", use), turn("user", `{"type":"tool_result","tool_use_id":"c1","content":[{"type":"tool_reference","tool_name":"keep"}]}`)}, false},
		{"the name of a found tool that goes", []string{turn("assistant", use), turn("user", `{"type":"tool_result","tool_use_id":"c1","content":[{"type":"tool_reference","tool_name":"drop"}]}`)}, true},
		{"a found tool with more", []string{turn("assistant", use), turn("user", `{"type":"tool_result","tool_use_id":"c1","content":[{"type":"tool_reference","tool_name":"keep","name":"drop"}]}`)}, true},
		{"a field that we do not know", []string{turn("assistant", use), turn("user", `{"type":"tool_result","tool_use_id":"c1","later":{"name":"drop"},"content":"x"}`)}, false},
		{"an id that cannot be told apart", []string{turn("assistant", `{"type":"tool_use","id":"c\ud800","name":"keep","input":{}}`), turn("user", `{"type":"tool_result","tool_use_id":"c\ud801","content":"x"}`)}, true},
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
		{"null in the reasoning before it", `{"type":"reasoning","id":"r1","summary":[],"content":null,"encrypted_content":null,"status":null},` + call + `,` + output, false},
		{"a field that we do not know", call + `,{"type":"function_call_output","call_id":"c1","output":"x","later":{"name":"drop"}}`, false},
		{"an id that cannot be told apart", `{"type":"function_call","call_id":"c\ud800","name":"keep","arguments":"{}"},{"type":"function_call_output","call_id":"c\ud801","output":"x"}`, true},
		{"an unknown part", call + `,{"type":"function_call_output","call_id":"c1","output":[{"type":"later","name":"drop"}]}`, true},
	} {
		t.Run("responses/"+tc.name, func(t *testing.T) {
			assertNonToolStrip(t, false, `"input":[{"role":"user","content":"hi"},`+tc.items+`]`, tc.refuse)
		})
	}
}

// A tool that the provider runs leaves its calls and their results in the history.
// While the policy lets it stay, they keep no other tool in the request.
func TestNativeStripReadsTheCallsOfTheProvidersOwnTools(t *testing.T) {
	const (
		search    = `{"type":"web_search_20250305","name":"web_search"}`
		fetch     = `{"type":"web_fetch_20250910","name":"web_fetch"}`
		code      = `{"type":"code_execution_20250825","name":"code_execution"}`
		searched  = `{"type":"server_tool_use","id":"s1","name":"web_search","input":{"query":"drop"}}`
		found     = `{"type":"web_search_tool_result","tool_use_id":"s1","content":[{"type":"web_search_result","url":"https://example.invalid","title":"drop","encrypted_content":"e","page_age":null}]}`
		mcp       = `,"mcp_servers":[{"type":"url","url":"https://example.invalid","name":"files"}]`
		mcpCall   = `{"type":"mcp_tool_use","id":"m1","name":"drop","server_name":"files","input":{}}`
		mcpResult = `{"type":"mcp_tool_result","tool_use_id":"m1","is_error":false,"content":[{"type":"text","text":"drop"}]}`
		drop      = `{"name":"drop","input_schema":{}}`

		toolSearch = `{"type":"server_tool_use","id":"t1","name":"tool_search_tool_regex","input":{"query":"x"}}`
	)
	for _, tc := range []struct {
		name, tools, more, blocks string
		refuse                    bool
	}{
		{"a search", search, "", searched + `,` + found + `,{"type":"text","text":"found"}`, false},
		{"a search that failed", search, "", searched + `,{"type":"web_search_tool_result","tool_use_id":"s1","content":{"type":"web_search_tool_result_error","error_code":"unavailable"}}`, false},
		{"a page", fetch, "", `{"type":"server_tool_use","id":"s1","name":"web_fetch","input":{"url":"u"}},{"type":"web_fetch_tool_result","tool_use_id":"s1","content":{"type":"web_fetch_result","url":"u","content":{"type":"document","source":{"type":"text","media_type":"text/plain","data":"drop"}}}}`, false},
		{"a command", code, "", `{"type":"server_tool_use","id":"s1","name":"bash_code_execution","input":{"command":"ls"}},{"type":"bash_code_execution_tool_result","tool_use_id":"s1","content":{"type":"bash_code_execution_result","stdout":"drop","stderr":"","return_code":0,"content":[]}}`, false},
		{"an MCP server", "", mcp, mcpCall + `,` + mcpResult, false},
		{"a search that the request offers no more", fetch, "", searched + `,` + found, false},
		{"a result without its call", search, "", found, true},
		{"a result that does not fit its call, for the provider to refuse", search, "", searched + `,{"type":"web_fetch_tool_result","tool_use_id":"s1","content":{"type":"web_fetch_result","url":"u"}}`, false},
		{"a call in a result", search, "", searched + `,{"type":"web_search_tool_result","tool_use_id":"s1","content":[{"type":"tool_use","id":"c1","name":"drop","input":{}}]}`, true},
		{"an MCP server that the request offers no more", search, "", mcpCall + `,` + mcpResult, false},
		{"the names of tools that a search found", search, "", toolSearch + `,{"type":"tool_search_tool_result","tool_use_id":"t1","content":{"type":"tool_search_tool_search_result","tool_references":[{"type":"tool_reference","tool_name":"keep"}]}}`, false},
		{"the name of the tool that goes among them", search, "", toolSearch + `,{"type":"tool_search_tool_result","tool_use_id":"t1","content":{"type":"tool_search_tool_search_result","tool_references":[{"type":"tool_reference","tool_name":"drop"}]}}`, true},
	} {
		t.Run("messages/"+tc.name, func(t *testing.T) {
			tools := drop
			if tc.tools != "" {
				tools = tc.tools + "," + drop
			}
			body := `{"messages":[{"role":"user","content":"hi"},{"role":"assistant","content":[` + tc.blocks + `]},{"role":"user","content":"go on"}]` + tc.more + `,"tools":[` + tools + `]}`
			assertStripped(t, Anthropic([]byte(body)), "drop", strings.Replace(strings.Replace(body, ","+drop, "", 1), drop, "", 1), tc.refuse)
		})
	}
	// The policy takes the provider's tool itself out: its calls hold the request.
	t.Run("messages/the search goes", func(t *testing.T) {
		body := `{"messages":[{"role":"assistant","content":[` + searched + `,` + found + `]}],"tools":[{"name":"keep","input_schema":{}},` + search + `]}`
		assertStripped(t, Anthropic([]byte(body)), "web_search_20250305", "", true)
	})
	t.Run("messages/the MCP server goes", func(t *testing.T) {
		body := `{"messages":[{"role":"assistant","content":[` + mcpCall + `,` + mcpResult + `]}]` + mcp + `,"tools":[{"name":"keep","input_schema":{}}]}`
		assertStripped(t, Anthropic([]byte(body)), "mcp:files", "", true)
	})
	t.Run("responses/the search goes", func(t *testing.T) {
		body := `{"input":[{"role":"user","content":"hi"},{"type":"web_search_call","id":"w1","status":"completed"}],"tools":[{"type":"function","name":"keep"},{"type":"web_search"}]}`
		assertStripped(t, Responses([]byte(body)), "web_search", "", true)
	})
	for _, tc := range []struct {
		name, tool, item string
		refuse           bool
	}{
		{"a search", `{"type":"web_search"}`, `{"type":"web_search_call","id":"w1","status":"completed","action":{"type":"search","query":"drop"}}`, false},
		{"a search in files", `{"type":"file_search","vector_store_ids":["v"]}`, `{"type":"file_search_call","id":"w1","status":"completed","queries":["drop"],"results":null}`, false},
		{"code", `{"type":"code_interpreter","container":{"type":"auto"}}`, `{"type":"code_interpreter_call","id":"w1","status":"completed","code":"drop","container_id":"k","outputs":null}`, false},
		{"a picture", `{"type":"image_generation"}`, `{"type":"image_generation_call","id":"w1","status":"completed","result":"aGk="}`, false},
		{"a search that the request offers no more", `{"type":"image_generation"}`, `{"type":"web_search_call","id":"w1","status":"completed"}`, false},
		{"a second reference", `{"type":"web_search"}`, `{"type":"web_search_call","id":"w1","status":"completed","tool_call_id":"c9"}`, true},
	} {
		t.Run("responses/"+tc.name, func(t *testing.T) {
			body := `{"input":[{"role":"user","content":"hi"},` + tc.item + `],"tools":[` + tc.tool + `,{"type":"function","name":"drop"}]}`
			assertStripped(t, Responses([]byte(body)), "drop", strings.Replace(body, `,{"type":"function","name":"drop"}`, "", 1), tc.refuse)
		})
	}
}

// assertStripped takes the tool named goes out of r, and wants the body want or a
// refusal that changes nothing.
func assertStripped(t *testing.T, r *NativeRequest, goes, want string, refuse bool) {
	t.Helper()
	before := string(r.Body())
	snapshot, err := r.ToolSnapshot(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	var keep []ToolID
	for i := range snapshot.Len() {
		if tool, _ := snapshot.Tool(i); tool.PolicyName() != goes {
			keep = append(keep, tool.ID())
		}
	}
	if len(keep) != snapshot.Len()-1 {
		t.Fatalf("%q is not one of the tools", goes)
	}
	for _, named := range snapshot.Named() {
		keep = append(keep, named.ID())
	}
	err = r.ApplyToolFilter(context.Background(), snapshot, keep)
	if refuse {
		want = before
	}
	if (err != nil) != refuse || string(r.Body()) != want {
		t.Fatalf("error %v, body\n%s\nwant (refused: %v)\n%s", err, r.Body(), refuse, want)
	}
}

// A request that continues a stored response brings the results of its calls. The
// gateway has that response, and finds the calls there.
func TestNativeStripReadsTheCallsOfTheStoredResponse(t *testing.T) {
	stored := func(items string) func(string) []byte {
		return func(id string) []byte {
			if id != "resp_1" {
				return nil
			}
			return []byte(`{"id":"resp_1","output":[{"type":"reasoning","id":"r","summary":[]},` + items + `]}`)
		}
	}
	const keep, drop = `{"type":"function_call","call_id":"c1","name":"keep","arguments":"{}"}`, `{"type":"function_call","call_id":"c1","name":"drop","arguments":"{}"}`
	const result = `[{"type":"function_call_output","call_id":"c1","output":"x"}]`
	for _, tc := range []struct {
		name, previous, input string
		stored                func(string) []byte
		refuse                bool
	}{
		{"its call", `"previous_response_id":"resp_1"`, result, stored(keep), false},
		{"a question", `"previous_response_id":"resp_1"`, `"and now?"`, stored(keep), false},
		{"another call", `"previous_response_id":"resp_1"`, `[{"type":"function_call_output","call_id":"c2","output":"x"}]`, stored(keep), true},
		{"a call of the tool that goes", `"previous_response_id":"resp_1"`, result, stored(drop), true},
		{"a response that is not kept", `"previous_response_id":"resp_2"`, result, stored(keep), true},
		{"no store", `"previous_response_id":"resp_1"`, result, nil, true},
		{"none, as null", `"previous_response_id":null,"conversation":null`, `"hi"`, nil, false},
		{"a conversation", `"conversation":"conv_1"`, result, stored(keep), true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body := `{` + tc.previous + `,"input":` + tc.input + `,"tools":[{"type":"function","name":"keep"},{"type":"function","name":"drop"}]}`
			r := Responses([]byte(body))
			r.ContinuesStored(tc.stored)
			assertStripped(t, r, "drop", strings.Replace(body, `,{"type":"function","name":"drop"}`, "", 1), tc.refuse)
		})
	}
}

// The result of a call can have every field that the types of the official SDKs have
// (FunctionCallOutput and ResponseFunctionToolCallOutputItem of openai,
// ToolResultBlockParam and BetaToolResultBlockParam of anthropic). Only a field that
// names the tool that goes keeps it in the request.
func TestNativeStripTakesEveryDocumentedFieldOfAResult(t *testing.T) {
	const (
		callID = `"call_id":"c1"`
		useID  = `"tool_use_id":"c1"`
	)
	for _, tc := range []struct {
		messages bool
		field    string
		values   []string
		refused  string // a value that names the tool that goes
	}{
		{false, "id", []string{`"fco_1"`, "null"}, ""},
		{false, "output", []string{`"x"`, `[{"type":"input_text","text":"x"}]`}, ""},
		{false, "status", []string{`"completed"`, `"incomplete"`, "null"}, ""},
		{false, "caller", []string{`{"type":"direct"}`, `{"type":"program","caller_id":"p1"}`, "null"}, ""},
		{false, "created_by", []string{`"user_1"`, "null"}, ""},
		{false, "name", []string{`"keep"`, "null"}, `"drop"`},
		{false, "namespace", []string{`"files"`, "null"}, `"drop"`},
		{true, "content", []string{`"x"`, `[{"type":"text","text":"x"}]`}, ""},
		{true, "is_error", []string{"true", "false"}, ""},
		{true, "cache_control", []string{`{"type":"ephemeral"}`, "null"}, ""},
		{true, "status", []string{`"running"`, `"completed"`, `"failed"`}, ""},
		{true, "toolset_name", []string{`"files"`, "null"}, `"drop"`},
	} {
		values := tc.values
		if tc.refused != "" {
			values = append(values, tc.refused)
		}
		for _, value := range values {
			field := `"` + tc.field + `":` + value
			fields := `"input":[{"role":"user","content":"hi"},{"type":"function_call",` + callID + `,"name":"keep","arguments":"{}"},{"type":"function_call_output",` + callID + `,` + field + `}]`
			if tc.messages {
				fields = `"messages":[{"role":"user","content":"hi"},{"role":"assistant","content":[{"type":"tool_use","id":"c1","name":"keep","input":{}}]},{"role":"user","content":[{"type":"tool_result",` + useID + `,` + field + `}]}]`
			}
			t.Run(field, func(t *testing.T) { assertNonToolStrip(t, tc.messages, fields, value == tc.refused) })
		}
	}
}

// What a coding agent keeps of its conversation over the Responses API: calls of custom
// tools and of MCP servers, questions whether a server may be called, and what was said
// before, sealed. None of it keeps the tool that goes in the request, unless it is of
// that tool.
func TestNativeStripReadsWhatACodingAgentKeeps(t *testing.T) {
	const (
		patch  = `{"type":"custom","name":"keep","format":{"type":"text"}}`
		server = `{"type":"mcp","server_label":"files","server_url":"https://example.invalid","require_approval":"never"}`
		fn     = `{"type":"function","name":"drop"}`

		call     = `{"type":"custom_tool_call","call_id":"c1","name":"keep","input":"*** drop"}`
		output   = `{"type":"custom_tool_call_output","call_id":"c1","output":"drop","status":"completed","caller":{"type":"direct"}}`
		list     = `{"type":"mcp_list_tools","id":"l1","server_label":"files","tools":[{"name":"drop","input_schema":{}}]}`
		mcpCall  = `{"type":"mcp_call","id":"m1","server_label":"files","name":"drop","arguments":"{}","output":"x","error":null}`
		question = `{"type":"mcp_approval_request","id":"a1","server_label":"files","name":"drop","arguments":"{}"}`
		answer   = `{"type":"mcp_approval_response","approval_request_id":"a1","approve":true}`
	)
	for _, tc := range []struct {
		name, tools, more, items string
		goes                     string // its declaration
		names                    string // its name for the policy
		refuse                   bool
	}{
		{"a custom tool", patch, "", call + `,` + output, fn, "drop", false},
		{"a custom tool, chosen", patch, `"tool_choice":{"type":"custom","name":"keep"},`, call + `,` + output, fn, "drop", false},
		{"a custom tool goes", `{"type":"function","name":"keep"}`, "", `{"type":"function_call","call_id":"c1","name":"keep","arguments":"{}"},{"type":"function_call_output","call_id":"c1","output":"x"}`, `{"type":"custom","name":"drop"}`, "drop", false},
		{"a call of the custom tool that goes", `{"type":"function","name":"keep"}`, "", `{"type":"custom_tool_call","call_id":"c1","name":"drop","input":"x"}`, `{"type":"custom","name":"drop"}`, "drop", true},
		{"the custom tool that goes is chosen", patch, `"tool_choice":{"type":"custom","name":"drop"},`, call, `{"type":"custom","name":"drop"}`, "drop", true},
		{"the output of another call", patch, "", call + `,{"type":"custom_tool_call_output","call_id":"c2","output":"x"}`, fn, "drop", true},
		{"an MCP server", server, "", list + `,` + mcpCall, fn, "drop", false},
		{"an MCP server, chosen", server, `"tool_choice":{"type":"mcp","server_label":"files","name":"drop"},`, list, fn, "drop", false},
		{"a question and its answer", server, "", question + `,` + answer, fn, "drop", false},
		{"an answer without its question", server, "", answer, fn, "drop", true},
		{"an answer with the id of a call", patch + `,` + server, "", call + `,{"type":"mcp_approval_response","approval_request_id":"c1","approve":true}`, fn, "drop", true},
		{"a call of a server without a label", server, "", `{"type":"mcp_call","id":"m1","name":"x","arguments":"{}"}`, fn, "drop", true},
		{"the tools of a server whose label is no text", server, "", `{"type":"mcp_list_tools","id":"l1","server_label":7,"tools":[]}`, fn, "drop", true},
		{"an MCP server that is offered no more", patch, "", list + `,` + mcpCall + `,` + question + `,` + answer, fn, "drop", false},
		{"an MCP server goes", patch, "", call + `,` + output, server, "mcp:files", false},
		{"a call of the MCP server that goes", patch, "", mcpCall, server, "mcp:files", true},
		{"the tools of the MCP server that goes", patch, "", list, server, "mcp:files", true},
		{"a question for the MCP server that goes", patch, "", question, server, "mcp:files", true},
		{"the MCP server that goes is chosen", patch, `"tool_choice":{"type":"mcp","server_label":"files"},`, call, server, "mcp:files", true},
		{"what was said before, sealed", patch, "", `{"type":"compaction","id":"cmp_1","encrypted_content":"e"},` + call + `,` + output, fn, "drop", false},
		{"the request to seal it", patch, "", call + `,` + output + `,{"type":"compaction_trigger"}`, fn, "drop", false},
		{"a kind that nobody knows", patch, "", `{"type":"later_item","id":"x"}`, fn, "drop", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body := `{` + tc.more + `"input":[{"role":"user","content":"hi"},` + tc.items + `],"tools":[` + tc.tools + `,` + tc.goes + `]}`
			assertStripped(t, Responses([]byte(body)), tc.names, strings.Replace(body, `,`+tc.goes, "", 1), tc.refuse)
		})
	}
	stored := func(string) []byte {
		return []byte(`{"id":"resp_1","output":[` + call + `,` + question + `]}`)
	}
	for name, tc := range map[string]struct {
		input  string
		tools  string
		refuse bool
	}{
		"a custom call in the stored response": {output, patch + `,` + server, false},
		"a question in the stored response":    {answer, patch + `,` + server, false},
		"another question":                     {`{"type":"mcp_approval_response","approval_request_id":"a2","approve":true}`, server, true},
	} {
		t.Run(name, func(t *testing.T) {
			body := `{"previous_response_id":"resp_1","input":[` + tc.input + `],"tools":[` + tc.tools + `,` + fn + `]}`
			r := Responses([]byte(body))
			r.ContinuesStored(stored)
			assertStripped(t, r, "drop", strings.Replace(body, `,`+fn, "", 1), tc.refuse)
		})
	}
	t.Run("a tool without a name", func(t *testing.T) {
		for _, tool := range []string{`{"type":"custom"}`, `{"type":"mcp","server_url":"u"}`, patch + `,` + patch, server + `,` + server, `{"type":"custom","name":"keep","custom":{"name":"drop"}}`} {
			if _, err := Responses([]byte(`{"input":"hi","tools":[` + tool + `]}`)).ToolSnapshot(context.Background()); err == nil {
				t.Errorf("%s was read", tool)
			}
		}
	})
}

// Two tools of a request can make the same kind of call. While one of them stays, the
// calls in the history are no reason to refuse the request.
func TestNativeStripKeepsTheCallsThatAToolThatStaysMakes(t *testing.T) {
	const searched = `{"type":"web_search_call","id":"w1","status":"completed"}`
	const fn, search, preview = `{"type":"function","name":"web_search"}`, `{"type":"web_search"}`, `{"type":"web_search_preview"}`
	for _, tc := range []struct{ stays, goes, name string }{
		{preview, fn, "web_search"}, // a function of the caller's own
		{preview, search, "web_search"},
		{search, preview, "web_search_preview"},
		{`{"type":"web_search_2025_08_26"}`, search, "web_search"},
	} {
		t.Run(tc.goes+" beside "+tc.stays, func(t *testing.T) {
			body := `{"input":[{"role":"user","content":"hi"},` + searched + `],"tools":[` + tc.stays + `,` + tc.goes + `]}`
			assertStripped(t, Responses([]byte(body)), tc.name, strings.Replace(body, `,`+tc.goes, "", 1), false)
		})
	}
	const code = `{"type":"server_tool_use","id":"s1","name":"code_execution","input":{"code":"1"}},{"type":"code_execution_tool_result","tool_use_id":"s1","content":{"type":"code_execution_result","stdout":"1"}}`
	const older, newer = `{"type":"code_execution_20250522","name":"code_execution"}`, `{"type":"code_execution_20250825","name":"code_execution"}`
	t.Run("two versions on Messages", func(t *testing.T) {
		body := `{"messages":[{"role":"assistant","content":[` + code + `]}],"tools":[` + newer + `,` + older + `]}`
		assertStripped(t, Anthropic([]byte(body)), "code_execution_20250522", strings.Replace(body, `,`+older, "", 1), false)
	})
}
