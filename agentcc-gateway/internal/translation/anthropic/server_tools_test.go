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
		if refusal != nil || !slices.Equal(names, tc.want) || strings.Join(drops, ",") != tc.drops {
			t.Errorf("%s: %v, named %v, want %v and %s (%v)", tc.name, names, drops, tc.want, tc.drops, refusal)
		}
	}
}
