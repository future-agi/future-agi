package mcpsec

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

func toolGuardTextResult(text string) *mcp.ToolCallResult {
	return &mcp.ToolCallResult{Content: []mcp.ContentPart{{Type: "text", Text: text}}}
}

// An invalid custom pattern refuses clean calls and results, alone or next to
// a valid one, and the reason does not quote the pattern.
func TestToolGuardInvalidCustomPatternRefuses(t *testing.T) {
	for _, patterns := range []interface{}{
		[]string{"(unclosed"},
		[]string{"codeword", "(unclosed"},
		[]interface{}{"(unclosed", "codeword"},
	} {
		g := NewToolGuard(map[string]interface{}{"custom_patterns": patterns})
		clean := map[string]interface{}{"q": "hello"}
		for name, v := range map[string]mcp.GuardVerdict{
			"arguments":    g.JudgePre("read_file", "server1", clean),
			"no arguments": g.JudgePre("read_file", "server1", nil),
			"result":       g.JudgePost("read_file", "server1", toolGuardTextResult("hello")),
		} {
			if v.Blocked != mcp.CheckCustomPatterns || v.Reason == "" {
				t.Errorf("%v, %s: verdict %+v, want a refusal by %q", patterns, name, v, mcp.CheckCustomPatterns)
			}
			if len(v.Checked) != 1 || v.Checked[0] != mcp.CheckCustomPatterns {
				t.Errorf("%v, %s: checked %v, want only %q", patterns, name, v.Checked, mcp.CheckCustomPatterns)
			}
			if strings.Contains(v.Reason, "unclosed") {
				t.Errorf("%v, %s: reason %q quotes the pattern", patterns, name, v.Reason)
			}
		}
		if g.CheckPre("read_file", "server1", clean) == "" {
			t.Errorf("%v: CheckPre let the call through", patterns)
		}
		if g.CheckPost("read_file", "server1", toolGuardTextResult("hello")) == "" {
			t.Errorf("%v: CheckPost let the result through", patterns)
		}
	}
}

// Custom patterns apply only to the directions that are validated. A call is
// refused up front when only its result would be.
func TestToolGuardInvalidCustomPatternFollowsValidation(t *testing.T) {
	for _, tc := range []struct {
		inputs, outputs bool
		pre, post       string
	}{
		{true, true, mcp.CheckCustomPatterns, mcp.CheckCustomPatterns},
		{true, false, mcp.CheckCustomPatterns, ""},
		{false, true, mcp.CheckCustomPatterns, mcp.CheckCustomPatterns},
		{false, false, "", ""},
	} {
		g := NewToolGuard(map[string]interface{}{
			"custom_patterns":  []string{"(unclosed"},
			"validate_inputs":  tc.inputs,
			"validate_outputs": tc.outputs,
		})
		pre := g.JudgePre("read_file", "server1", map[string]interface{}{"q": "hello"})
		if pre.Blocked != tc.pre || (pre.Reason != "") != (tc.pre != "") {
			t.Errorf("inputs %v, outputs %v: call verdict %+v, want blocked %q", tc.inputs, tc.outputs, pre, tc.pre)
		}
		post := g.JudgePost("read_file", "server1", toolGuardTextResult("hello"))
		if post.Blocked != tc.post || (post.Reason != "") != (tc.post != "") {
			t.Errorf("inputs %v, outputs %v: result verdict %+v, want blocked %q", tc.inputs, tc.outputs, post, tc.post)
		}
	}
}

func TestToolGuardValidCustomPatterns(t *testing.T) {
	g := NewToolGuard(map[string]interface{}{
		"custom_patterns": []string{"(?i)codeword", `secret-\d+`},
	})

	for text, want := range map[string]string{
		"hello":        "",
		"the CodeWord": mcp.CheckCustomPatterns,
		"secret-42":    mcp.CheckCustomPatterns,
	} {
		pre := g.JudgePre("read_file", "server1", map[string]interface{}{"q": text})
		if pre.Blocked != want || (pre.Reason != "") != (want != "") {
			t.Errorf("arguments %q: verdict %+v, want blocked %q", text, pre, want)
		}
		post := g.JudgePost("read_file", "server1", toolGuardTextResult(text))
		if post.Blocked != want || (post.Reason != "") != (want != "") {
			t.Errorf("result %q: verdict %+v, want blocked %q", text, post, want)
		}
	}
}
