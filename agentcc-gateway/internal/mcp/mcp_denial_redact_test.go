package mcp

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
	"syscall"
	"testing"
	"time"
)

// denialRedactCase is one upstream failure text: secret is the synthetic
// credential that must not reach the client ("" for a control).
type denialRedactCase struct {
	name, text, secret string
}

func denialRedactCases() []denialRedactCase {
	wrap := func(u string) string {
		return `Post "` + u + `": dial tcp 10.0.0.1:443: connect: connection refused`
	}
	return []denialRedactCase{
		{"query_key", wrap("https://provider.invalid/v1/chat?alt=sse&key=SYNTHQK0001"), "SYNTHQK0001"},
		{"query_access_token", wrap("https://provider.invalid/v1/chat?access_token=SYNTHAT0002"), "SYNTHAT0002"},
		{"userinfo_user_pass", wrap("https://svc-acct:SYNTHPW0003@provider.invalid/v1/chat"), "SYNTHPW0003"},
		{"userinfo_user_only", wrap("https://SYNTHUT0004@provider.invalid/v1/chat"), "SYNTHUT0004"},
		{"bad_escape_query", wrap("https://provider.invalid/v1/chat?q=SYNTHBE0005%zz"), "SYNTHBE0005"},
		{"control_rate_limit", "provider error (HTTP 429): rate limit reached, retry in 30s", ""},
		{"control_plain_url", `Post "https://provider.invalid/v1/chat": EOF`, ""},
	}
}

// callGatewayRaw posts one tools/call and returns the raw client-visible body
// with its decoded in-band denial.
func callGatewayRaw(t *testing.T, s *Server, session, name string) (string, map[string]json.RawMessage, ErrorObject) {
	t.Helper()
	raw := json.RawMessage(`{"name":"` + name + `"}`)
	w := postMCP(t, s, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsCall, Params: raw}, map[string]string{"MCP-Session-Id": session})
	body := w.Body.String()
	meta, obj := denialOf(t, decodeResponse(t, w))
	return body, meta, obj
}

// checkDenialRedacted asserts the secret is absent from the body and the
// denial message while the host stays readable; a control is unchanged.
func checkDenialRedacted(t *testing.T, c denialRedactCase, body, got, wantControl string) {
	t.Helper()
	if c.secret == "" {
		if got != wantControl {
			t.Errorf("control message = %q, want unchanged %q", got, wantControl)
		}
		return
	}
	if strings.Contains(body, c.secret) {
		t.Errorf("client-visible body carries %s: %s", c.secret, body)
	}
	if strings.Contains(got, c.secret) {
		t.Errorf("denial message carries %s: %q", c.secret, got)
	}
	if !strings.Contains(got, "provider.invalid") {
		t.Errorf("denial message lost the host: %q", got)
	}
}

// TestMCPDenialUpstreamErrorRedacted: an upstream JSON-RPC error whose
// message echoes a provider URL reaches the client as the in-band
// upstream_error (error.message and _meta upstream_error.message) through
// upstreamFailure's privacy.RedactCredentials, which misses userinfo
// credentials and query values that do not parse, so those reach the client.
func TestMCPDenialUpstreamErrorRedacted(t *testing.T) {
	for _, c := range denialRedactCases() {
		t.Run(c.name, func(t *testing.T) {
			f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
				f.onCall = func(fakeRequest, func(any)) (any, *RPCError) {
					return nil, &RPCError{Code: -32000, Message: c.text}
				}
			})
			s, session := gatewayWith(t, "up", f, ClientConfig{}, 5*time.Second)
			body, meta, obj := callGatewayRaw(t, s, session, "up_echo")
			if obj.Code != "upstream_error" {
				t.Fatalf("error object %+v, want upstream_error; body %s", obj, body)
			}
			var kept struct {
				Code    int    `json:"code"`
				Message string `json:"message"`
			}
			if err := json.Unmarshal(meta[MetaKeyUpstreamError], &kept); err != nil || kept.Code != -32000 {
				t.Fatalf("_meta[%s] = %s, want the upstream's code", MetaKeyUpstreamError, meta[MetaKeyUpstreamError])
			}
			checkDenialRedacted(t, c, body, obj.Message, "upstream error -32000: "+c.text)
			checkDenialRedacted(t, c, body, kept.Message, c.text)
		})
	}
}

// providerRoundTripper serves a client configured with a provider URL: every
// request but tools/call goes to the fake upstream; tools/call fails with
// fail, which net/http reports as Post "<configured URL>": <fail>.
type providerRoundTripper struct {
	fake string
	fail error
}

func (p providerRoundTripper) RoundTrip(r *http.Request) (*http.Response, error) {
	if r.Method == http.MethodPost && r.Body != nil {
		data, _ := io.ReadAll(r.Body)
		_ = r.Body.Close()
		var m Message
		if json.Unmarshal(data, &m) == nil && m.Method == MethodToolsCall {
			return nil, p.fail
		}
		r = r.Clone(r.Context())
		r.Body = io.NopCloser(bytes.NewReader(data))
	} else {
		r = r.Clone(r.Context())
	}
	u, err := url.Parse(p.fake)
	if err != nil {
		return nil, err
	}
	r.URL, r.Host = u, u.Host
	return http.DefaultTransport.RoundTrip(r)
}

// TestMCPDenialTransportErrorRedacted: a tools/call to an upstream whose
// configured URL carries a credential fails in transport; net/http's error
// text names that URL and reaches the client's in-band upstream_error through
// scrubbed(err), which misses user-only tokens and query values that do not
// parse, so those reach the client (net/http itself masks a user:pass password).
func TestMCPDenialTransportErrorRedacted(t *testing.T) {
	refused := &net.OpError{Op: "dial", Net: "tcp", Addr: &net.TCPAddr{IP: net.IPv4(10, 0, 0, 1), Port: 443},
		Err: os.NewSyscallError("connect", syscall.ECONNREFUSED)}
	const plain = "https://provider.invalid/v1/chat"
	cases := []struct {
		name, url string
		fail      error
		secret    string
		control   string // a control's error text, expected unchanged
	}{
		{"query_key", "https://provider.invalid/v1/chat?alt=sse&key=SYNTHQK0001", refused, "SYNTHQK0001", ""},
		{"query_access_token", "https://provider.invalid/v1/chat?access_token=SYNTHAT0002", refused, "SYNTHAT0002", ""},
		{"userinfo_user_pass", "https://svc-acct:SYNTHPW0003@provider.invalid/v1/chat", refused, "SYNTHPW0003", ""},
		{"userinfo_user_only", "https://SYNTHUT0004@provider.invalid/v1/chat", refused, "SYNTHUT0004", ""},
		{"bad_escape_query", "https://provider.invalid/v1/chat?q=SYNTHBE0005%zz", refused, "SYNTHBE0005", ""},
		{"control_rate_limit", plain, errors.New("provider error (HTTP 429): rate limit reached, retry in 30s"), "",
			`Post "https://provider.invalid/v1/chat": provider error (HTTP 429): rate limit reached, retry in 30s`},
		{"control_plain_url", plain, io.EOF, "", `Post "https://provider.invalid/v1/chat": EOF`},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			f := newFakeUpstream(t, "/mcp", nil)
			rt := providerRoundTripper{fake: f.URLPath(), fail: c.fail}
			cfg := ClientConfig{URL: c.url, RuntimeClient: func(time.Duration, string, ...string) *http.Client {
				return &http.Client{Transport: rt}
			}}
			s, session := gatewayWith(t, "up", f, cfg, 5*time.Second)
			body, _, obj := callGatewayRaw(t, s, session, "up_echo")
			md, _ := obj.Metadata.(map[string]any)
			if obj.Code != "upstream_error" || md["attribution"] != "network" || !strings.HasPrefix(obj.Message, "tool call failed: ") {
				t.Fatalf("error object %+v, want a network upstream_error from scrubbed(err); body %s", obj, body)
			}
			want := ""
			if c.control != "" {
				want = "tool call failed: http request: " + c.control
			}
			checkDenialRedacted(t, denialRedactCase{name: c.name, secret: c.secret}, body, obj.Message, want)
		})
	}
}
