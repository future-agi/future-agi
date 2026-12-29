package agentbudget

import (
	"net/url"
	"strings"
	"testing"
)

// runResumePathCases pins the resume path for scopes a raw path would send
// somewhere else: the scope is one encodeURIComponent segment, and "." and
// ".." go as the "~." and "~.." aliases the Console sends and Django maps back.
var runResumePathCases = []struct{ scope, want string }{
	{"run-1", "/agentcc/mcp/runs/run-1/resume/"},
	{"test-run:1", "/agentcc/mcp/runs/test-run%3A1/resume/"},
	{"a/b", "/agentcc/mcp/runs/a%2Fb/resume/"},
	{"a/../b", "/agentcc/mcp/runs/a%2F..%2Fb/resume/"},
	{".", "/agentcc/mcp/runs/~./resume/"},
	{"..", "/agentcc/mcp/runs/~../resume/"},
	{"x?y#z", "/agentcc/mcp/runs/x%3Fy%23z/resume/"},
	{"50%", "/agentcc/mcp/runs/50%25/resume/"},
	{"a b", "/agentcc/mcp/runs/a%20b/resume/"},
	{"r!~*'()_-.Z9@+&=,;$", "/agentcc/mcp/runs/r!~*'()_-.Z9%40%2B%26%3D%2C%3B%24/resume/"},
	{"run-é", "/agentcc/mcp/runs/run-%C3%A9/resume/"},
}

func TestRunResumePathEncodesScopeAsOneSegment(t *testing.T) {
	for _, tc := range runResumePathCases {
		got := RunResumePath(tc.scope)
		if got != tc.want {
			t.Errorf("RunResumePath(%q) = %q; want %q", tc.scope, got, tc.want)
			continue
		}
		segment := strings.TrimSuffix(strings.TrimPrefix(got, "/agentcc/mcp/runs/"), "/resume/")
		if strings.Contains(segment, "/") || strings.ContainsAny(segment, "?#") {
			t.Errorf("RunResumePath(%q) segment %q is not one path segment", tc.scope, segment)
		}
		decoded, err := url.PathUnescape(segment)
		if err != nil {
			t.Errorf("PathUnescape(%q): %v", segment, err)
			continue
		}
		if decoded == "~." || decoded == "~.." {
			decoded = decoded[1:]
		}
		if decoded != tc.scope {
			t.Errorf("RunResumePath(%q) round-trips to %q", tc.scope, decoded)
		}
	}
}

func TestRunStoppedNamesEncodedResumePath(t *testing.T) {
	for _, tc := range runResumePathCases {
		msg := ErrRunStopped(tc.scope, "stopped_by_admin").Message
		if !strings.Contains(msg, "or with POST "+tc.want+". ") {
			t.Errorf("ErrRunStopped(%q) message = %q; want it to name POST %s", tc.scope, msg, tc.want)
		}
	}
}
