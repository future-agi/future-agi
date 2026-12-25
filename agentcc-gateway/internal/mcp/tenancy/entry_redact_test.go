package tenancy

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/url"
	"strings"
	"syscall"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/ratelimit"
)

// setErr keeps how a server failed as its last_error, which
// GET /-/mcp/status serves, both for the entry and for the pending
// replacement that status() reports in its place. The server's address can
// carry a credential in any part, so only its scheme and host are named.
func TestEntryNamesTheSchemeAndHostOnly(t *testing.T) {
	for _, tc := range []struct{ name, url, want string }{
		{"user and password", "https://svc:SYNTHPASS@mcp.provider.invalid/mcp", " https://mcp.provider.invalid"},
		{"user-only token", "https://SYNTHTOKEN@mcp.provider.invalid/mcp", " https://mcp.provider.invalid"},
		{"key in the query", "https://mcp.provider.invalid/mcp?key=SYNTHKEY", " https://mcp.provider.invalid"},
		{"key in the path", "https://mcp.provider.invalid/api/mcp/s/SYNTHPATHKEY/mcp", " https://mcp.provider.invalid"},
		{"key in the fragment", "https://mcp.provider.invalid/mcp#SYNTHKEY", " https://mcp.provider.invalid"},
		{"a port", "https://mcp.provider.invalid:8443/s/SYNTHPATHKEY", " https://mcp.provider.invalid:8443"},
		{"a slash in the password", "https://svc:SYNTH/PASS@mcp.provider.invalid/mcp", ""},
		{"a slash in the user", "https://SYNTH/TOKEN@mcp.provider.invalid/mcp", ""},
		{"a bad escape", "https://mcp.provider.invalid/SYNTH%zz", ""},
		{"no address", "", ""},
	} {
		connectErr := &url.Error{Op: "Post", URL: tc.url, Err: &net.OpError{Op: "dial", Err: &net.DNSError{Err: "no such host", Name: "mcp.provider.invalid", IsNotFound: true}}}
		want := "connect" + tc.want + ": no such host"
		t.Run(tc.name, func(t *testing.T) {
			e := redactTestEntry(tc.url)
			e.setErr(connectErr)
			if got := e.status().LastError; got != want {
				t.Errorf("last_error = %q, want %q", got, want)
			}
		})
		t.Run(tc.name+", its pending replacement", func(t *testing.T) {
			e := redactTestEntry("https://earlier.invalid/mcp")
			e.pending = redactTestEntry(tc.url)
			e.pending.setErr(connectErr)
			if got := e.status().LastError; got != want {
				t.Errorf("last_error = %q, want %q", got, want)
			}
		})
	}
}

// An error is named by what it is. The log line says the same, and an error that
// the gateway does not know says no more than that it failed.
func TestEntryErrorIsInTheGatewaysWords(t *testing.T) {
	const serverSays = "unknown key SYNTHKEY at /s/SYNTHKEY/mcp"
	for _, tc := range []struct {
		err  error
		want string
	}{
		{&mcp.HTTPStatusError{Status: 401, Body: serverSays}, "connect https://mcp.provider.invalid: http 401"},
		{&mcp.HTTPStatusError{Status: 403, RPC: &mcp.RPCError{Code: -32001, Message: serverSays}}, "connect https://mcp.provider.invalid: http 403"},
		{mcp.AtStep("tools/list", &mcp.HTTPStatusError{Status: 500, Body: serverSays}), "tools/list https://mcp.provider.invalid: http 500"},
		{fmt.Errorf("connect mcp server %q: %w", "srv", mcp.AtStep("initialize", errors.New(serverSays))), "initialize https://mcp.provider.invalid: failed"},
		{errors.New(serverSays), "connect https://mcp.provider.invalid: failed"},
		{errors.New("connection refused, http 401, said " + serverSays), "connect https://mcp.provider.invalid: failed"},
		{fmt.Errorf("%s: %w", serverSays, syscall.ECONNREFUSED), "connect https://mcp.provider.invalid: connection refused"},
		{fmt.Errorf("%s: %w", serverSays, syscall.ENETUNREACH), "connect https://mcp.provider.invalid: network unreachable"},
		{fmt.Errorf("%s: %w", serverSays, context.DeadlineExceeded), "connect https://mcp.provider.invalid: timed out"},
		{fmt.Errorf("%s: %w", serverSays, io.ErrUnexpectedEOF), "connect https://mcp.provider.invalid: connection closed"},
		{&ratelimit.Error{RetryAfterSec: 3}, "connect https://mcp.provider.invalid: rate limited"},
		{errNotSignedIn, "not connected: the organization's account is not signed in; an Owner or Admin signs it in"},
		{fmt.Errorf("%s: %w", serverSays, errBuiltinUnregistered), "the built-in server is not registered"},
		{mcp.CredentialRequired("srv", "expired"), "Connect your account for this server to use its tools."},
		{&mcp.Denial{Code: "connector_disabled", Message: serverSays}, "refused by the gateway (connector_disabled)"},
	} {
		e := redactTestEntry("https://mcp.provider.invalid/s/SYNTHKEY/mcp")
		if logged := e.setErr(tc.err); logged != e.status().LastError {
			t.Errorf("logged %q, shown %q", logged, e.status().LastError)
		}
		if got := e.status().LastError; got != tc.want {
			t.Errorf("%v:\n  last_error = %q\n        want = %q", tc.err, got, tc.want)
		}
	}
}

// A settings error is the gateway's own text; an address in it is cut.
func TestSettingsErrorKeepsItsTextButNoAddress(t *testing.T) {
	for text, want := range map[string]string{
		`server "crm": transport "ws" is not http or sse`:                       `server "crm": transport "ws" is not http or sse`,
		"url https://svc:SYNTHPASS@mcp.provider.invalid/s/SYNTHKEY does not do": "url https://mcp.provider.invalid does not do",
		`url https:\/\/mcp.provider.invalid\/s\/SYNTHKEY does not do`:           "url https://mcp.provider.invalid does not do",
		"url https://SYNTH/PASS@mcp.provider.invalid does not do":               "url https://mcp.provider.invalid does not do",
	} {
		got := withoutAddresses(text)
		if got != want || strings.Contains(got, "SYNTH") {
			t.Errorf("%s\n  shown: %s\n  want:  %s", text, got, want)
		}
	}
}

// redactTestEntry is an entry with only what setErr and status read.
func redactTestEntry(address string) *entry {
	e := &entry{id: "srv", users: map[string]*userClient{}}
	sp := spec{id: "srv"}
	sp.client.URL = address
	e.sp.Store(&sp)
	return e
}
