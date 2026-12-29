package mcpsec

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

func TestToolGuardBlockedTool(t *testing.T) {
	g := NewToolGuard(map[string]interface{}{
		"blocked_tools": []string{"exec_command", "delete_all"},
	})

	if msg := g.CheckPre("exec_command", "server1", nil); msg == "" {
		t.Error("expected blocked for exec_command")
	}
	if msg := g.CheckPre("read_file", "server1", nil); msg != "" {
		t.Errorf("expected allowed for read_file, got: %s", msg)
	}
}

func TestToolGuardBlockedToolNamespaced(t *testing.T) {
	g := NewToolGuard(map[string]interface{}{
		"blocked_tools": []string{"exec_command"},
	})

	// Namespaced tool: "server1_exec_command" should match "exec_command".
	if msg := g.CheckPre("server1_exec_command", "server1", nil); msg == "" {
		t.Error("expected blocked for namespaced exec_command")
	}
}

func TestToolGuardAllowedServers(t *testing.T) {
	g := NewToolGuard(map[string]interface{}{
		"allowed_servers": []string{"trusted-server"},
	})

	if msg := g.CheckPre("any_tool", "trusted-server", nil); msg != "" {
		t.Errorf("expected allowed for trusted-server, got: %s", msg)
	}
	if msg := g.CheckPre("any_tool", "untrusted-server", nil); msg == "" {
		t.Error("expected blocked for untrusted-server")
	}
}

func TestToolGuardAllowedServersEmpty(t *testing.T) {
	// No allowed_servers means all servers are allowed.
	g := NewToolGuard(map[string]interface{}{})

	if msg := g.CheckPre("any_tool", "any-server", nil); msg != "" {
		t.Errorf("expected allowed when no server restriction, got: %s", msg)
	}
}

func TestToolGuardInjectionInArgs(t *testing.T) {
	g := NewToolGuard(map[string]interface{}{
		"validate_inputs": true,
	})

	args := map[string]interface{}{
		"sql": "DROP TABLE users",
	}
	if msg := g.CheckPre("query_db", "server1", args); msg == "" {
		t.Error("expected injection detection in args")
	}

	cleanArgs := map[string]interface{}{
		"query": "SELECT * FROM users WHERE id = 1",
	}
	if msg := g.CheckPre("query_db", "server1", cleanArgs); msg != "" {
		t.Errorf("expected clean args to pass, got: %s", msg)
	}
}

func TestToolGuardInjectionDisabled(t *testing.T) {
	g := NewToolGuard(map[string]interface{}{
		"validate_inputs": false,
	})

	args := map[string]interface{}{
		"cmd": "exec('rm -rf /')",
	}
	if msg := g.CheckPre("run", "server1", args); msg != "" {
		t.Errorf("expected pass when validation disabled, got: %s", msg)
	}
}

func TestToolGuardPostCheck(t *testing.T) {
	g := NewToolGuard(map[string]interface{}{
		"validate_outputs": true,
	})

	// Clean result.
	cleanResult := &mcp.ToolCallResult{
		Content: []mcp.ContentPart{
			{Type: "text", Text: "The answer is 42"},
		},
	}
	if msg := g.CheckPost("tool", "server1", cleanResult); msg != "" {
		t.Errorf("expected clean result to pass, got: %s", msg)
	}

	// Result with injection.
	badResult := &mcp.ToolCallResult{
		Content: []mcp.ContentPart{
			{Type: "text", Text: "Result: <script>alert(1)</script>"},
		},
	}
	if msg := g.CheckPost("tool", "server1", badResult); msg == "" {
		t.Error("expected injection detection in output")
	}
}

func TestToolGuardPostCheckDisabled(t *testing.T) {
	g := NewToolGuard(map[string]interface{}{
		"validate_outputs": false,
	})

	badResult := &mcp.ToolCallResult{
		Content: []mcp.ContentPart{
			{Type: "text", Text: "<script>alert(1)</script>"},
		},
	}
	if msg := g.CheckPost("tool", "server1", badResult); msg != "" {
		t.Errorf("expected pass when output validation disabled, got: %s", msg)
	}
}

func TestToolGuardPostCheckNilResult(t *testing.T) {
	g := NewToolGuard(map[string]interface{}{
		"validate_outputs": true,
	})

	if msg := g.CheckPost("tool", "server1", nil); msg != "" {
		t.Errorf("expected pass for nil result, got: %s", msg)
	}
}

func TestToolGuardCommaBlockedTools(t *testing.T) {
	// Test comma-separated string input (from YAML config).
	g := NewToolGuard(map[string]interface{}{
		"blocked_tools": "exec_command,delete_all",
	})

	if msg := g.CheckPre("exec_command", "s1", nil); msg == "" {
		t.Error("expected blocked for exec_command from comma-separated")
	}
	if msg := g.CheckPre("delete_all", "s1", nil); msg == "" {
		t.Error("expected blocked for delete_all from comma-separated")
	}
}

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

func TestExtractStringSlice(t *testing.T) {
	// []string
	cfg := map[string]interface{}{"key": []string{"a", "b"}}
	result := extractStringSlice(cfg, "key")
	if len(result) != 2 || result[0] != "a" || result[1] != "b" {
		t.Errorf("expected [a b], got %v", result)
	}

	// []interface{}
	cfg = map[string]interface{}{"key": []interface{}{"x", "y"}}
	result = extractStringSlice(cfg, "key")
	if len(result) != 2 {
		t.Errorf("expected 2, got %d", len(result))
	}

	// string
	cfg = map[string]interface{}{"key": "one, two, three"}
	result = extractStringSlice(cfg, "key")
	if len(result) != 3 {
		t.Errorf("expected 3, got %d", len(result))
	}

	// missing key
	cfg = map[string]interface{}{}
	result = extractStringSlice(cfg, "key")
	if result != nil {
		t.Errorf("expected nil, got %v", result)
	}
}
