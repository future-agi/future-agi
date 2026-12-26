package anthropic

import (
	"slices"
	"strings"
	"testing"
)

// A tool that Anthropic runs is no function of the client: it is left out and named, and a
// request that is about it is refused.
func TestToolsThatAnthropicRuns(t *testing.T) {
	const own, search = `{"name":"look","input_schema":{"type":"object"}}`, `{"type":"web_search_20250305","name":"web_search","max_uses":3}`
	const hi = `{"role":"user","content":"hi"}`
	const called = hi + `,{"role":"assistant","content":[{"type":"tool_use","id":"t","name":"web_search","input":{}}]},{"role":"user","content":[{"type":"tool_result","tool_use_id":"t","content":"x"}]}`
	result := func(use, result, name string) string {
		return hi + `,{"role":"assistant","content":[{"type":"` + use + `","id":"s","name":"` + name + `","input":{}},{"type":"` + result + `","tool_use_id":"s","content":[]},{"type":"text","text":"It is sunny."}]},` + hi
	}
	searched := result("server_tool_use", "web_search_tool_result", "web_search")
	for _, tc := range []struct {
		name, tools, more, messages string
		want                        []string
		drops                       string
	}{
		{"web search", search + "," + own, "", hi, []string{"look"}, "web_search_unsupported"},
		{"two versions of it", search + "," + own + `,{"type":"web_search_20270101","name":"web_search"}`, "", hi, []string{"look"}, "web_search_unsupported"},
		{"the others", own + `,{"type":"web_fetch_20260318","name":"web_fetch"},{"type":"code_execution_20260521","name":"code_execution"},{"type":"advisor_20260301","name":"advisor"},{"type":"mcp_toolset","mcp_server_name":"m"},{"type":"tool_search_tool_bm25_20251119","name":"tool_search_tool_bm25"}`,
			"", hi, []string{"look"}, "web_fetch_unsupported,code_execution_unsupported,server_tool_unsupported"},
		{"tools that the client runs", own + `,{"type":"bash_20250124","name":"bash"},{"type":"custom","name":"mine","input_schema":{"type":"object"}}`, "", hi, []string{"look", "bash", "mine"}, ""},
		{"any tool is asked for", search + "," + own, `"tool_choice":{"type":"any"},`, hi, []string{"look"}, "web_search_unsupported"},
		{"another is asked for", search + "," + own, `"tool_choice":{"type":"tool","name":"look"},`, hi, []string{"look"}, "web_search_unsupported"},
		{"called before", search + "," + own, "", called, []string{"web_search", "look"}, ""},
		{"called before, and the only one", search, "", called, []string{"web_search"}, ""},
		{"no tools", "", "", hi, nil, ""},
		{"the only one", search, "", hi, nil, "refused: web_search"},
		{"the only ones", search + `,{"type":"web_fetch_20260318","name":"web_fetch"}`, "", hi, nil, "refused: web_search"},
		{"asked for", `{"type":"web_fetch_20260318","name":"web_fetch"},` + search + "," + own, `"tool_choice":{"type":"tool","name":"web_search"},`, hi, nil, "refused: web_search"},
		{"the only one, in a conversation with its results", search, `"tool_choice":{"type":"auto","disable_parallel_tool_use":true},`, searched, nil, "web_search_unsupported"},
		{"the same with code", `{"type":"code_execution_20260521","name":"code_execution"}`, "", result("server_tool_use", "bash_code_execution_tool_result", "bash_code_execution"), nil, "code_execution_unsupported"},
		{"the same with a remote server", `{"type":"mcp_toolset","mcp_server_name":"m"}`, "", result("mcp_tool_use", "mcp_tool_result", "find"), nil, "server_tool_unsupported"},
		{"results of another tool", `{"type":"web_fetch_20260318","name":"web_fetch"}`, "", searched, nil, "refused: web_fetch"},
		{"results, and it is asked for again", search, `"tool_choice":{"type":"tool","name":"web_search"},`, searched, nil, "refused: web_search"},
		{"results, and any tool is asked for", search, `"tool_choice":{"type":"any"},`, searched, nil, "refused: web_search"},
		{"only the word", search, "", `{"role":"user","content":"what is a web_search_tool_result?"}`, nil, "refused: web_search"},
	} {
		body := []byte(`{"model":"m","max_tokens":9,` + tc.more + `"tools":[` + tc.tools + `],"messages":[` + tc.messages + `]}`)
		out, _, err := New().RequestToCanonical(body)
		if err != nil {
			t.Fatal(tc.name, err)
		}
		drops, refusal := LeaveOutServerTools(body, out)
		if tool, refused := strings.CutPrefix(tc.drops, "refused: "); refused {
			if refusal == nil || refusal.Status != 400 || refusal.Code != "server_tool_unsupported" || !strings.HasPrefix(refusal.Message, "The tool "+tool+" runs at Anthropic") {
				t.Errorf("%s: refused with %v", tc.name, refusal)
			}
			continue
		}
		var names []string
		for _, tool := range out.Tools {
			names = append(names, tool.Function.Name)
		}
		if len(names) == 0 && (out.ToolChoice != nil || out.ParallelToolCalls != nil) {
			t.Errorf("%s: tool_choice %s without a tool", tc.name, out.ToolChoice)
		}
		if refusal != nil || !slices.Equal(names, tc.want) || strings.Join(drops, ",") != tc.drops {
			t.Errorf("%s: %v, named %v, want %v and %s (%v)", tc.name, names, drops, tc.want, tc.drops, refusal)
		}
	}
}
