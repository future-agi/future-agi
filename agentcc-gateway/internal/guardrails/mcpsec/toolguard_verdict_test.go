package mcpsec

import (
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

// A verdict names the checks that ran, in their order, and the one that blocked.
func TestToolGuardVerdictNamesItsChecks(t *testing.T) {
	g := NewToolGuard(map[string]interface{}{
		"allowed_servers":  []string{"github"},
		"blocked_tools":    []string{"delete_repo"},
		"custom_patterns":  []string{"(?i)codeword"},
		"tool_rate_limits": map[string]int{"github_limited": 1},
	})
	g.CheckPre("github_limited", "github", nil) // uses the one call of the minute
	const (
		injection = "<script>alert(1)</script>"
		custom    = "the codeword"
	)
	args := func(s string) map[string]interface{} { return map[string]interface{}{"q": s} }
	result := func(s string) *mcp.ToolCallResult {
		return &mcp.ToolCallResult{Content: []mcp.ContentPart{{Type: "text", Text: s}}}
	}
	lists := []string{mcp.CheckAllowedServers, mcp.CheckBlockedTools}
	inputs := append(slices.Clone(lists), mcp.CheckValidateInputs, mcp.CheckCustomPatterns)
	outputs := []string{mcp.CheckValidateOutputs, mcp.CheckCustomPatterns}
	for _, tc := range []struct {
		name    string
		got     mcp.GuardVerdict
		checked []string
		blocked string
		refused bool
	}{
		{"server", g.JudgePre("slack_post", "slack", nil), lists[:1], mcp.CheckAllowedServers, true},
		{"tool", g.JudgePre("github_delete_repo", "github", nil), lists, mcp.CheckBlockedTools, true},
		{"rate limit", g.JudgePre("github_limited", "github", nil), lists, "", true},
		{"arguments", g.JudgePre("github_read", "github", args(injection)), inputs[:3], mcp.CheckValidateInputs, true},
		{"arguments, own pattern", g.JudgePre("github_read", "github", args(custom)), inputs, mcp.CheckCustomPatterns, true},
		{"clean arguments", g.JudgePre("github_read", "github", args("hello")), inputs, "", false},
		{"no arguments", g.JudgePre("github_read", "github", nil), lists, "", false},
		{"result", g.JudgePost("github_read", "github", result(injection)), outputs[:1], mcp.CheckValidateOutputs, true},
		{"result, own pattern", g.JudgePost("github_read", "github", result(custom)), outputs, mcp.CheckCustomPatterns, true},
		{"clean result", g.JudgePost("github_read", "github", result("hello")), outputs, "", false},
	} {
		if !slices.Equal(tc.got.Checked, tc.checked) || tc.got.Blocked != tc.blocked || (tc.got.Reason != "") != tc.refused {
			t.Errorf("%s: verdict %+v, want checked %v, blocked %q, refused %v", tc.name, tc.got, tc.checked, tc.blocked, tc.refused)
		}
	}
	off := NewToolGuard(map[string]interface{}{"validate_inputs": false, "validate_outputs": false})
	if v := off.JudgePre("github_read", "github", args(injection)); len(v.Checked) != 0 || v.Reason != "" {
		t.Errorf("a guard with every check off judged %+v", v)
	}
}
