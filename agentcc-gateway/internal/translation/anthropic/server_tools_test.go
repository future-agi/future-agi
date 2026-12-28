package anthropic

import (
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"
)

// A tool that Anthropic runs is no function of the client: it is left out and named, and
// a tool_choice that asks for it goes with it.
func TestToolsThatAnthropicRuns(t *testing.T) {
	const own, search = `{"name":"look","input_schema":{"type":"object"}}`, `{"type":"web_search_20250305","name":"web_search","max_uses":3}`
	const hi = `{"role":"user","content":"hi"}`
	const called = hi + `,{"role":"assistant","content":[{"type":"tool_use","id":"t","name":"web_search","input":{}}]},{"role":"user","content":[{"type":"tool_result","tool_use_id":"t","content":"x"}]}`
	const searched = hi + `,{"role":"assistant","content":[{"type":"server_tool_use","id":"s","name":"web_search","input":{}},{"type":"web_search_tool_result","tool_use_id":"s","content":[]},{"type":"text","text":"It is sunny."}]},` + hi
	for _, tc := range []struct {
		name, tools, more, messages string
		want                        []string
		choice, drops               string
	}{
		{"web search", search + "," + own, "", hi, []string{"look"}, "", "web_search_unsupported"},
		{"two versions of it", search + "," + own + `,{"type":"web_search_20270101","name":"web_search"}`, "", hi, []string{"look"}, "", "web_search_unsupported"},
		{"the others", own + `,{"type":"web_fetch_20260318","name":"web_fetch"},{"type":"code_execution_20260521","name":"code_execution"},{"type":"advisor_20260301","name":"advisor"},{"type":"mcp_toolset","mcp_server_name":"m"},{"type":"tool_search_tool_bm25_20251119","name":"tool_search_tool_bm25"}`,
			"", hi, []string{"look"}, "", "web_fetch_unsupported,code_execution_unsupported,server_tool_unsupported"},
		{"tools that the client runs", own + `,{"type":"bash_20250124","name":"bash"},{"type":"custom","name":"mine","input_schema":{"type":"object"}}`, "", hi, []string{"look", "bash", "mine"}, "", ""},
		{"any tool is asked for", search + "," + own, `"tool_choice":{"type":"any"},`, hi, []string{"look"}, `"required"`, "web_search_unsupported"},
		{"another is asked for", search + "," + own, `"tool_choice":{"type":"tool","name":"look"},`, hi, []string{"look"}, `{"function":{"name":"look"},"type":"function"}`, "web_search_unsupported"},
		{"it is asked for", `{"type":"web_fetch_20260318","name":"web_fetch"},` + search + "," + own, `"tool_choice":{"type":"tool","name":"web_search"},`, hi, []string{"look"}, "", "web_fetch_unsupported,web_search_unsupported"},
		{"called before", search + "," + own, "", called, []string{"web_search", "look"}, "", ""},
		{"called before, and the only one", search, `"tool_choice":{"type":"any"},`, called, []string{"web_search"}, `"required"`, ""},
		{"no tools", "", "", hi, nil, "", ""},
		{"the only one", search, "", hi, nil, "", "web_search_unsupported"},
		{"the only one, and any is asked for", search, `"tool_choice":{"type":"any","disable_parallel_tool_use":true},`, hi, nil, "", "web_search_unsupported"},
		{"the only one, and none is asked for", search, `"tool_choice":{"type":"none"},`, hi, nil, "", "web_search_unsupported"},
		{"the only one, and it is asked for", search, `"tool_choice":{"type":"tool","name":"web_search"},`, hi, nil, "", "web_search_unsupported"},
		{"the only one, in a conversation with its results", search, "", searched, nil, "", "web_search_unsupported"},
	} {
		body := []byte(`{"model":"m","max_tokens":9,` + tc.more + `"tools":[` + tc.tools + `],"messages":[` + tc.messages + `]}`)
		out, _, err := New().RequestToCanonical(body)
		if err != nil {
			t.Fatal(tc.name, err)
		}
		drops := LeaveOutServerTools(body, out)
		var names []string
		for _, tool := range out.Tools {
			names = append(names, tool.Function.Name)
		}
		if !slices.Equal(names, tc.want) || strings.Join(drops, ",") != tc.drops || string(out.ToolChoice) != tc.choice {
			t.Errorf("%s: %v, tool_choice %s, named %v, want %v, %s and %s", tc.name, names, out.ToolChoice, drops, tc.want, tc.choice, tc.drops)
		}
		if len(names) == 0 && out.ParallelToolCalls != nil {
			t.Errorf("%s: parallel_tool_calls without a tool", tc.name)
		}
	}
}

// The work grows with the size of the request, not with its tools times its messages.
func TestManyToolsThatAnthropicRuns(t *testing.T) {
	const many = 50_000
	var tools, calls []string
	for i := range many {
		tools = append(tools, fmt.Sprintf(`{"type":"web_search_20250305","name":"s%d"}`, i))
		calls = append(calls, fmt.Sprintf(`{"type":"tool_use","id":"t%d","name":"f%d","input":{}}`, i, i))
	}
	body := []byte(`{"model":"m","max_tokens":9,"tools":[` + strings.Join(tools, ",") + `],"messages":[{"role":"assistant","content":[` + strings.Join(calls, ",") + `]},
		{"role":"user","content":"` + strings.Repeat("web_search_tool_result ", 3<<20/23) + `"}]}`)
	out, _, err := New().RequestToCanonical(body)
	if err != nil {
		t.Fatal(err)
	}
	start := time.Now()
	drops := LeaveOutServerTools(body, out)
	if took := time.Since(start); took > 5*time.Second || len(out.Tools) != 0 || len(drops) != 1 {
		t.Errorf("%d tools are left after %v, named %v", len(out.Tools), took, drops)
	}
}
