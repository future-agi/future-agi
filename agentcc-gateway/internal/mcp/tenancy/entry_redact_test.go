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
// reach last_error; the scheme, the host and the error text must. The key can stand
// in any part of the address, so nothing else of the address is kept.
func TestEntrySetErrRedactsURLCredentials(t *testing.T) {
	for _, tc := range []struct{ name, url, keep string }{
		{"user and password", "https://svc:SYNTHPASS@mcp.provider.invalid/mcp", "https://mcp.provider.invalid\""},
		{"user-only token", "https://SYNTHTOKEN@mcp.provider.invalid/mcp", "https://mcp.provider.invalid\""},
		{"key in the query", "https://mcp.provider.invalid/mcp?key=SYNTHKEY", "https://mcp.provider.invalid\""},
		{"sig beside a harmless param", "https://mcp.provider.invalid/sse?alt=sse&sig=SYNTHSIG", "https://mcp.provider.invalid\""},
		{"api_key in the query", "https://mcp.provider.invalid/mcp?api_key=SYNTHAPIKEY", "https://mcp.provider.invalid\""},
		{"access_token in the query", "https://mcp.provider.invalid/mcp?access_token=SYNTHACCESSTOKEN", "https://mcp.provider.invalid\""},
		{"key in the path", "https://mcp.provider.invalid/api/mcp/s/SYNTHPATHKEY/mcp", "https://mcp.provider.invalid\""},
		{"key in the fragment", "https://mcp.provider.invalid/mcp#SYNTHKEY", "https://mcp.provider.invalid\""},
		{"a slash in the password", "https://svc:SYNTH/PASS@mcp.provider.invalid/mcp", "Post \"https://"},
		{"a port", "https://mcp.provider.invalid:8443/s/SYNTHPATHKEY", "https://mcp.provider.invalid:8443\""},
		{"a bad escape in the query", "https://mcp.provider.invalid/mcp?key=SYNTHKEY%zz", "https://mcp.provider.invalid\""},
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
		`Post "https://mcp.provider.invalid": dial tcp: lookup mcp.provider.invalid: no such host`,
		"upstream returned 502: bad gateway",
	} {
		e := redactTestEntry()
		e.setErr(errors.New(msg))
		if got := e.status().LastError; got != msg {
			t.Errorf("last_error was rewritten:\n  recorded: %s\n  kept:     %s", msg, got)
		}
	}
}

// A server can name what it was asked for in its own answer, and an error repeats
// that answer: as an address, as a path, or the key alone, also in JSON.
func TestEntryErrorHidesTheAddressAServerRepeats(t *testing.T) {
	const path, query, user = "SYNTHpathKEY012345", "SYNTHquery/KEY", "SYNTHuserKEY"
	configured := "https://" + user + "@mcp.provider.invalid/api/v1/s/" + path + "/mcp?team=" + url.QueryEscape(query)
	for _, answer := range []string{
		"upstream returned 404: no route for /api/v1/s/" + path + "/mcp",
		"upstream returned 401: unknown key " + path,
		"upstream returned 403: team " + query + " is closed",
		"upstream returned 403: team " + url.QueryEscape(query) + " is closed",
		"upstream returned 401: " + user + " may not",
		`upstream returned 500: {"url":"https:\/\/mcp.provider.invalid\/api\/v1\/s\/` + path + `\/mcp"}`,
		`upstream returned 302: Location http://other.invalid/s/` + path,
	} {
		e := redactTestEntry()
		sp := spec{id: "srv"}
		sp.client.URL = configured
		e.sp.Store(&sp)
		if logged := e.setErr(errors.New(answer)); logged != e.status().LastError {
			t.Errorf("logged %q, shown %q", logged, e.status().LastError)
		}
		got := e.status().LastError
		if strings.Contains(got, "SYNTH") {
			t.Errorf("last_error carries a credential: %s", got)
		}
		if !strings.HasPrefix(got, answer[:len("upstream returned 404: ")]) {
			t.Errorf("last_error lost what the server answered: %s", got)
		}
	}
}

// redactTestEntry is an entry with only what setErr and status read.
func redactTestEntry() *entry {
	e := &entry{id: "srv", users: map[string]*userClient{}}
	e.sp.Store(&spec{id: "srv"})
	return e
}
