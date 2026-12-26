package anthropic

import (
	"slices"
	"strings"
	"testing"
)

// A tool that Anthropic runs is no function of the client: it is left out and named, unless
// the request makes no sense without it.
func TestToolsThatAnthropicRuns(t *testing.T) {
	const own, search = `{"name":"look","input_schema":{"type":"object"}}`, `{"type":"web_search_20250305","name":"web_search","max_uses":3}`
	const hi = `{"role":"user","content":"hi"}`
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
		{"the only one", search, "", hi, []string{"web_search"}, ""},
		{"asked for", search + "," + own, `"tool_choice":{"type":"tool","name":"web_search"},`, hi, []string{"web_search", "look"}, ""},
		{"any tool is asked for", search + "," + own, `"tool_choice":{"type":"any"},`, hi, []string{"look"}, "web_search_unsupported"},
		{"called before", search + "," + own, "", hi + `,{"role":"assistant","content":[{"type":"tool_use","id":"t","name":"web_search","input":{}}]},{"role":"user","content":[{"type":"tool_result","tool_use_id":"t","content":"x"}]}`,
			[]string{"web_search", "look"}, ""},
	} {
		out, drops, err := New().RequestToCanonical([]byte(`{"model":"m","max_tokens":9,` + tc.more + `"tools":[` + tc.tools + `],"messages":[` + tc.messages + `]}`))
		if err != nil {
			t.Fatal(tc.name, err)
		}
		var names []string
		for _, tool := range out.Tools {
			names = append(names, tool.Function.Name)
		}
		if !slices.Equal(names, tc.want) || strings.Join(drops, ",") != tc.drops {
			t.Errorf("%s: %v, named %v, want %v and %s", tc.name, names, drops, tc.want, tc.drops)
		}
	}
}
