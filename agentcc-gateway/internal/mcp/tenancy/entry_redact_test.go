package tenancy

import (
	"errors"
	"net/url"
	"strings"
	"testing"
)

// setErr keeps a connect error as the server's last_error, which
// GET /-/mcp/status serves, both for the entry and for the pending
// replacement that status() reports in its place. A connect error can be a
// *url.Error carrying the URL it tried, so a credential in that URL must not
// reach last_error; the host, path and error text must.
func TestEntrySetErrRedactsURLCredentials(t *testing.T) {
	for _, tc := range []struct{ name, url, keep string }{
		{"user and password", "https://svc:SYNTHPASS@mcp.provider.invalid/mcp", "mcp.provider.invalid/mcp"},
		{"user-only token", "https://SYNTHTOKEN@mcp.provider.invalid/mcp", "mcp.provider.invalid/mcp"},
		{"key in the query", "https://mcp.provider.invalid/mcp?key=SYNTHKEY", "mcp.provider.invalid/mcp"},
		{"sig beside a harmless param", "https://mcp.provider.invalid/sse?alt=sse&sig=SYNTHSIG", "alt=sse"},
		{"api_key in the query", "https://mcp.provider.invalid/mcp?api_key=SYNTHAPIKEY", "mcp.provider.invalid/mcp"},
		{"access_token in the query", "https://mcp.provider.invalid/mcp?access_token=SYNTHACCESSTOKEN", "mcp.provider.invalid/mcp"},
		{"a bad escape in the query", "https://mcp.provider.invalid/mcp?key=SYNTHKEY%zz", "mcp.provider.invalid/mcp"},
	} {
		connectErr := &url.Error{Op: "Post", URL: tc.url, Err: errors.New("dial tcp: lookup mcp.provider.invalid: no such host")}
		check := func(t *testing.T, got string) {
			t.Helper()
			if strings.Contains(got, "SYNTH") {
				t.Errorf("last_error carries a credential: %s", got)
			}
			for _, keep := range []string{tc.keep, "no such host"} {
				if !strings.Contains(got, keep) {
					t.Errorf("last_error lost %q, which is diagnostic, not secret: %s", keep, got)
				}
			}
		}
		t.Run(tc.name+", the entry", func(t *testing.T) {
			e := redactTestEntry()
			e.setErr(connectErr)
			check(t, e.status().LastError)
		})
		t.Run(tc.name+", its pending replacement", func(t *testing.T) {
			e := redactTestEntry()
			e.pending = redactTestEntry()
			e.pending.setErr(connectErr)
			check(t, e.status().LastError)
		})
	}
}

// Control: an error with no credential in it is kept as it was.
func TestEntrySetErrKeepsPlainError(t *testing.T) {
	for _, msg := range []string{
		"not signed in",
		`Post "https://mcp.provider.invalid/mcp": dial tcp: lookup mcp.provider.invalid: no such host`,
	} {
		e := redactTestEntry()
		e.setErr(errors.New(msg))
		if got := e.status().LastError; got != msg {
			t.Errorf("last_error was rewritten:\n  recorded: %s\n  kept:     %s", msg, got)
		}
	}
}

// redactTestEntry is an entry with only what setErr and status read.
func redactTestEntry() *entry {
	e := &entry{id: "srv", users: map[string]*userClient{}}
	e.sp.Store(&spec{id: "srv"})
	return e
}
