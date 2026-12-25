package mcp

import (
	"strings"
	"testing"
)

func TestRunResumeRecoveryNamesEncodedResumePath(t *testing.T) {
	cases := []struct{ scope, want string }{
		{"run-1", "/agentcc/mcp/runs/run-1/resume/"},
		{"test-run:1", "/agentcc/mcp/runs/test-run%3A1/resume/"},
		{"a/b", "/agentcc/mcp/runs/a%2Fb/resume/"},
		{"a/../b", "/agentcc/mcp/runs/a%2F..%2Fb/resume/"},
		{".", "/agentcc/mcp/runs/~./resume/"},
		{"..", "/agentcc/mcp/runs/~../resume/"},
		{"x?y#z", "/agentcc/mcp/runs/x%3Fy%23z/resume/"},
		{"50%", "/agentcc/mcp/runs/50%25/resume/"},
		{"a b", "/agentcc/mcp/runs/a%20b/resume/"},
	}
	for _, tc := range cases {
		got := runResumeRecovery(tc.scope)
		want := "An Owner or Admin can resume this run, with a fresh tool-call allowance, in Connectors & MCP > Analytics & tool calls > Call log, or with POST " + tc.want + "."
		if got != want {
			t.Errorf("runResumeRecovery(%q) = %q; want %q", tc.scope, got, want)
		}
		if !strings.HasSuffix(got, "/resume/.") {
			t.Errorf("runResumeRecovery(%q) = %q; want it to end at the resume path", tc.scope, got)
		}
	}
}
