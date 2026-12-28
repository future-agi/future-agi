package connectorproxy

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/http/httptrace"
	"strings"
	"syscall"
	"testing"
	"time"
	"unicode/utf16"

	answers "github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

type proxyRoundTrip func(*http.Request) (*http.Response, error)

func (f proxyRoundTrip) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

const syntheticProxyCredential = "synthetic-proxy-credential-only-7b9"

func proxyHarness(t *testing.T, trip proxyRoundTrip) (*Handler, *manifest.Proxy, *mcp.AuthOverride) {
	t.Helper()
	declaration := &manifest.Proxy{BaseURL: "https://api.vendor.example/v1", AllowedMethods: []string{"GET", "POST"}}
	auth := &mcp.AuthOverride{Header: http.Header{"Authorization": {"Bearer " + syntheticProxyCredential}}}
	h := &Handler{transport: trip, resolve: func(_ *http.Request, id string) (*manifest.Proxy, *mcp.AuthOverride, *Error) {
		if id != "mine" {
			t.Fatalf("wrong server %q", id)
		}
		return declaration, auth, nil
	}}
	return h, declaration, auth
}

func proxyCall(h *Handler, raw string) *httptest.ResponseRecorder {
	w := httptest.NewRecorder()
	h.Serve(w, httptest.NewRequest("POST", "/v1/connectors/mine/proxy", strings.NewReader(raw)), "mine")
	return w
}

func proxyResponse(status int, body string) *http.Response {
	return &http.Response{StatusCode: status, Header: http.Header{"Content-Type": {"application/json"}}, Body: io.NopCloser(strings.NewReader(body))}
}

func TestProxyForwardAndStrip(t *testing.T) {
	calls := 0
	h, _, _ := proxyHarness(t, func(r *http.Request) (*http.Response, error) {
		calls++
		if r.URL.String() != "https://api.vendor.example/v1/items?q=a%26b" || r.Method != "POST" {
			t.Fatalf("wrong destination %v", r.URL)
		}
		if r.Header.Get("Authorization") != "Bearer "+syntheticProxyCredential {
			t.Fatal("existing credential missing or overwritten")
		}
		for _, name := range []string{"Cookie", "Host", "Connection", "X-Drop", "Proxy-Authorization", "Keep-Alive", "TE", "Trailer", "Transfer-Encoding", "Upgrade", "X-Api-Key", "X-Forwarded-Host", "X-HTTP-Method-Override"} {
			if r.Header.Get(name) != "" {
				t.Fatalf("forwarded %s", name)
			}
		}
		if r.Header.Get("Content-Type") != "application/json" || r.Header.Get("X-Request-Tag") != "test" {
			t.Fatal("safe headers lost")
		}
		body, _ := io.ReadAll(r.Body)
		if string(body) != `{"name":"one"}` {
			t.Fatalf("body=%s", body)
		}
		resp := proxyResponse(201, `{"ok":true}`)
		resp.Header.Set("Set-Cookie", syntheticProxyCredential)
		resp.Header.Set("X-Echo", syntheticProxyCredential)
		return resp, nil
	})
	w := proxyCall(h, `{"method":"POST","path":"/items","query":{"q":"a&b"},"headers":{"authorization":"caller","Cookie":"caller","Host":"evil.example","Connection":"X-Drop","X-Drop":"drop","Proxy-Authorization":"caller","Keep-Alive":"yes","TE":"trailers","Trailer":"X-End","Transfer-Encoding":"chunked","Upgrade":"websocket","X-Api-Key":"caller","X-Forwarded-Host":"evil.example","X-HTTP-Method-Override":"DELETE","Content-Type":"application/json","X-Request-Tag":"test"},"body":{"name":"one"}}`)
	if w.Code != 201 || w.Body.String() != `{"ok":true}` || calls != 1 {
		t.Fatalf("status=%d body=%s calls=%d", w.Code, w.Body, calls)
	}
	if w.Header().Get("Set-Cookie") != "" || w.Header().Get("X-Echo") != "" {
		t.Fatal("upstream headers leaked")
	}
}

func TestProxyConnectionHeaderNominationsAreCaseInsensitive(t *testing.T) {
	h := cleanHeaders(map[string]string{"Connection": "X-One", "connection": "X-Two", "X-One": "one", "X-Two": "two"})
	if h.Get("X-One") != "" || h.Get("X-Two") != "" || h.Get("Connection") != "" {
		t.Fatal("a mixed-case Connection nomination survived")
	}
}

func TestProxyRefusesPathsAndMethods(t *testing.T) {
	h, _, _ := proxyHarness(t, func(*http.Request) (*http.Response, error) { t.Fatal("invalid request dispatched"); return nil, nil })
	for _, path := range []string{"", "https://evil.example/x", "//evil.example/x", "/../x", "/a/../../x", "/%2e%2e/x", "/%c0%ae%c0%ae/x", "/%252e%252e/x", "/a%2f..%2fb", "/a\\..\\b", "/%255c..%255cb", "/a?host=evil", "/a#fragment", "/a\n", "/a:scheme", "/a//b"} {
		raw, _ := json.Marshal(map[string]string{"method": "GET", "path": path})
		if w := proxyCall(h, string(raw)); w.Code != 400 {
			t.Errorf("path=%q status=%d", path, w.Code)
		}
	}
	for _, raw := range []string{`{"method":"DELETE","path":"/ok"}`, `{"method":"get","path":"/ok"}`, `{"method":"TRACE","path":"/ok"}`, `{"method":"GET","path":"/ok","unknown":true}`, `{"method":"GET","path":"/ok"} {}`, `null`} {
		if w := proxyCall(h, raw); w.Code != 400 {
			t.Errorf("request=%s status=%d", raw, w.Code)
		}
	}
}

func TestProxyCaps(t *testing.T) {
	calls := 0
	h, declaration, _ := proxyHarness(t, func(*http.Request) (*http.Response, error) { calls++; return proxyResponse(200, "12345"), nil })
	declaration.MaxRequestBytes = 4
	if w := proxyCall(h, `{"method":"POST","path":"/ok","body":"abc"}`); w.Code != 413 || calls != 0 {
		t.Fatal("oversized body dispatched")
	}
	if w := proxyCall(h, `{"method":"GET","path":"/ok","headers":{"X-Pad":"`+strings.Repeat("a", 65537)+`"}}`); w.Code != 413 || calls != 0 {
		t.Fatal("oversized envelope dispatched")
	}
	declaration.MaxResponseBytes = 4
	if w := proxyCall(h, `{"method":"GET","path":"/ok"}`); w.Code != 502 || strings.Contains(w.Body.String(), "12345") {
		t.Fatal("oversized response exposed")
	}
	declaration.MaxResponseBytes = 5
	if w := proxyCall(h, `{"method":"GET","path":"/ok"}`); w.Code != 200 || w.Body.String() != "12345" {
		t.Fatal("exact response cap rejected")
	}
}

func TestProxyRedirectAndCredentialNonDisclosure(t *testing.T) {
	var logs bytes.Buffer
	old := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(old)
	for _, mode := range []string{"redirect", "body", "escaped-body", "error"} {
		t.Run(mode, func(t *testing.T) {
			calls := 0
			h, _, _ := proxyHarness(t, func(*http.Request) (*http.Response, error) {
				calls++
				if mode == "error" {
					return nil, errors.New("echo " + syntheticProxyCredential)
				}
				resp := proxyResponse(200, syntheticProxyCredential)
				if mode == "escaped-body" {
					resp.Body = io.NopCloser(strings.NewReader(`"` + strings.ReplaceAll(syntheticProxyCredential, "-", fmt.Sprintf("%cu002d", 92)) + `"`))
				}
				if mode == "redirect" {
					resp.StatusCode = 302
					resp.Header.Set("Location", "https://evil.example/?token="+syntheticProxyCredential)
				}
				return resp, nil
			})
			w := proxyCall(h, `{"method":"GET","path":"/ok"}`)
			if calls != 1 || w.Code != 502 {
				t.Fatalf("calls=%d status=%d", calls, w.Code)
			}
			if strings.Contains(w.Body.String()+logs.String(), syntheticProxyCredential) || w.Header().Get("Location") != "" {
				t.Fatal("credential disclosed")
			}
		})
	}
}

func TestProxyCredentialRevocation(t *testing.T) {
	for _, phase := range []string{"before", "during", "expired", "cancelled"} {
		t.Run(phase, func(t *testing.T) {
			calls, checks := 0, 0
			h, _, auth := proxyHarness(t, func(*http.Request) (*http.Response, error) { calls++; return proxyResponse(200, "private data"), nil })
			auth.Check = func(context.Context) error {
				checks++
				if phase == "before" || phase == "during" && calls > 0 {
					return errors.New(syntheticProxyCredential)
				}
				return nil
			}
			if phase == "expired" {
				auth.ExpiresAt = time.Now().Add(-time.Second)
			}
			if phase == "cancelled" {
				life, cancel := context.WithCancel(context.Background())
				cancel()
				auth.Lifetime = life
			}
			w := proxyCall(h, `{"method":"GET","path":"/ok"}`)
			if w.Code != 409 || strings.Contains(w.Body.String(), "private data") || strings.Contains(w.Body.String(), syntheticProxyCredential) {
				t.Fatalf("revocation status=%d body=%s", w.Code, w.Body)
			}
			if phase != "during" && calls != 0 {
				t.Fatal("revoked credential dispatched")
			}
			if phase == "during" && (calls != 1 || checks < 2) {
				t.Fatal("completion not revalidated")
			}
		})
	}
}

func TestProxyDestinationBoundary(t *testing.T) {
	bases := []struct{ name, url, host, prefix string }{
		{"host-only", "https://api.vendor.example", "api.vendor.example", ""},
		{"root", "https://api.vendor.example/", "api.vendor.example", ""},
		{"prefixed", "https://api.vendor.example/v1", "api.vendor.example", "/v1"},
		{"trailing-slash", "https://api.vendor.example/v1/", "api.vendor.example", "/v1"},
		{"explicit-port", "https://api.vendor.example:8443/v1", "api.vendor.example:8443", "/v1"},
	}
	badPaths := []string{
		"//evil.example/x", "///evil.example/x", "%2f@evil.example/x", "%2F@evil.example/x",
		"%2fuser@evil.example/x", "%2fhost:443@evil.example/x", "%2fitems", "/%2f@evil.example/x",
		"/%2F/evil.example/x", "/items%2fchild", "/items%2Fchild", "/items%5cchild", "/items%5Cchild",
		"%5c@evil.example/x", "/%5Cevil.example/x", "/a\\b", "/\\evil.example/x",
		"/.", "/./x", "/x/./y", "/%2e", "/%2E/x", "/x/%2e/y", "/..", "/%2e%2E/x",
		"/%252f@evil.example/x", "/%255c/x", "/%252e/x", "/%", "/%2", "/%zz", "/%ff", "/%00",
	}
	goodPaths := []struct{ name, input, path, escaped string }{
		{"ordinary", "/items", "/items", "/items"},
		{"encoded-letter", "/%69tems", "/items", "/items"},
		{"space", "/items%20one", "/items one", "/items%20one"},
		{"unicode", "/caf%C3%A9", "/café", "/caf%C3%A9"},
		{"authority-looking-path", "/@evil.example/items", "/@evil.example/items", "/@evil.example/items"},
		{"encoded-at", "/%40evil.example/items", "/@evil.example/items", "/@evil.example/items"},
		{"root", "/", "/", "/"},
	}
	for _, base := range bases {
		t.Run(base.name, func(t *testing.T) {
			for _, path := range badPaths {
				t.Run(path, func(t *testing.T) {
					calls := 0
					h, declaration, _ := proxyHarness(t, func(*http.Request) (*http.Response, error) {
						calls++
						return proxyResponse(200, "should not dispatch"), nil
					})
					declaration.BaseURL = base.url
					raw, _ := json.Marshal(map[string]string{"method": "GET", "path": path})
					w := proxyCall(h, string(raw))
					if calls != 0 || w.Code != 400 || strings.TrimSpace(w.Body.String()) != `{"error":{"code":"proxy_invalid_request"}}` {
						t.Fatalf("status=%d calls=%d; invalid destination was not refused", w.Code, calls)
					}
				})
			}
			for _, path := range goodPaths {
				t.Run(path.name, func(t *testing.T) {
					calls := 0
					h, declaration, _ := proxyHarness(t, func(r *http.Request) (*http.Response, error) {
						calls++
						if r.URL.Scheme != "https" || r.URL.Host != base.host || r.Host != base.host || r.URL.User != nil || r.URL.Opaque != "" || r.URL.Fragment != "" {
							t.Fatal("declared origin changed")
						}
						if r.URL.Path != base.prefix+path.path || r.URL.RequestURI() != base.prefix+path.escaped {
							t.Fatalf("path not joined under declared base: %s", r.URL.RequestURI())
						}
						if r.Header.Get("Authorization") != "Bearer "+syntheticProxyCredential {
							t.Fatal("credential missing")
						}
						return proxyResponse(200, "vendor response"), nil
					})
					declaration.BaseURL = base.url
					raw, _ := json.Marshal(map[string]string{"method": "GET", "path": path.input})
					w := proxyCall(h, string(raw))
					if calls != 1 || w.Code != 200 || w.Body.String() != "vendor response" {
						t.Fatalf("status=%d calls=%d", w.Code, calls)
					}
				})
			}
		})
	}
}

func TestProxyInvalidBaseNeverDispatches(t *testing.T) {
	for _, base := range []string{"https://api.vendor.example%2f@evil.example", "https://api.vendor.example:bad", "https://api.vendor.example/%zz", "https://[bad", "https://user@api.vendor.example/v1"} {
		t.Run(base, func(t *testing.T) {
			h, declaration, _ := proxyHarness(t, func(*http.Request) (*http.Response, error) { t.Fatal("invalid base dispatched"); return nil, nil })
			declaration.BaseURL = base
			w := proxyCall(h, `{"method":"GET","path":"/ok"}`)
			if w.Code != 404 || strings.TrimSpace(w.Body.String()) != `{"error":{"code":"proxy_not_available"}}` {
				t.Fatalf("status=%d", w.Code)
			}
		})
	}
}

func proxyUnicodeSpelling(value string, upper bool) string {
	var out strings.Builder
	for _, unit := range utf16.Encode([]rune(value)) {
		digits := fmt.Sprintf("%04x", unit)
		if upper {
			digits = strings.ToUpper(digits)
		}
		fmt.Fprintf(&out, "%cu%s", 92, digits)
	}
	return out.String()
}

func TestProxyInspectsExactResponseBytes(t *testing.T) {
	var logs bytes.Buffer
	old := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(old)
	escaped := proxyUnicodeSpelling(syntheticProxyCredential, false)
	mixed := strings.ReplaceAll(syntheticProxyCredential, "-", fmt.Sprintf("%cu002D", 92))
	slashSecret := "synthetic/proxy+credential.end"
	slashEscaped := strings.ReplaceAll(slashSecret, "/", string(rune(92))+"/")
	quotedSecret := "synthetic/\"proxy" + string(rune(92)) + "credential.café-" + string(rune(0x10400))
	quoted, _ := json.Marshal(quotedSecret)
	quotedMixed := strings.ReplaceAll(string(quoted), "synthetic", proxyUnicodeSpelling("synthetic", false))
	for _, tc := range []struct {
		name, secret, body  string
		opaque, extraHeader bool
	}{
		{name: "raw", secret: syntheticProxyCredential, body: "raw=" + syntheticProxyCredential, opaque: true},
		{name: "mixed-unicode", secret: syntheticProxyCredential, body: `{"token":"` + mixed + `"}`},
		{name: "all-unicode", secret: syntheticProxyCredential, body: `"` + escaped + `"`},
		{name: "uppercase-hex", secret: syntheticProxyCredential, body: `"` + proxyUnicodeSpelling(syntheticProxyCredential, true) + `"`},
		{name: "discarded-duplicate-member", secret: syntheticProxyCredential, body: `{"token":"` + escaped + `","token":"safe"}`},
		{name: "last-duplicate-member", secret: syntheticProxyCredential, body: `{"token":"safe","token":"` + escaped + `"}`},
		{name: "member-name", secret: syntheticProxyCredential, body: `{"` + escaped + `":"safe"}`},
		{name: "nested-array", secret: syntheticProxyCredential, body: `{"items":[{"token":"prefix ` + mixed + ` suffix"}]}`},
		{name: "large-number-first", secret: syntheticProxyCredential, body: `{"number":1e10000,"token":"` + escaped + `"}`},
		{name: "large-number-last", secret: syntheticProxyCredential, body: `{"token":"` + escaped + `","number":-1e10000}`},
		{name: "escaped-slash", secret: slashSecret, body: `"` + slashEscaped + `"`},
		{name: "mixed-slash-unicode", secret: slashSecret, body: `"` + strings.ReplaceAll(slashEscaped, "proxy", proxyUnicodeSpelling("proxy", true)) + `"`},
		{name: "quotes-backslashes", secret: quotedSecret, body: quotedMixed},
		{name: "unicode-surrogate-pair", secret: quotedSecret, body: `"` + proxyUnicodeSpelling(quotedSecret, true) + `"`},
		{name: "malformed-json", secret: syntheticProxyCredential, body: `{"broken":,"token":"` + escaped + `"}`, opaque: true},
		{name: "opaque-escaped", secret: syntheticProxyCredential, body: "token=" + escaped, opaque: true},
		{name: "second-credential", secret: slashSecret, body: `{"token":"` + proxyUnicodeSpelling(slashSecret, false) + `"}`, extraHeader: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			logs.Reset()
			if !tc.opaque && !json.Valid([]byte(tc.body)) {
				t.Fatal("invalid JSON fixture")
			}
			calls := 0
			h, _, auth := proxyHarness(t, func(*http.Request) (*http.Response, error) { calls++; return proxyResponse(200, tc.body), nil })
			if tc.extraHeader {
				auth.Header.Set("X-Vendor-Token", tc.secret)
			} else {
				auth.Header.Set("Authorization", "Bearer "+tc.secret)
			}
			w := proxyCall(h, `{"method":"GET","path":"/ok"}`)
			if calls != 1 || w.Code != 502 || strings.TrimSpace(w.Body.String()) != `{"error":{"code":"proxy_upstream_failed"}}` {
				t.Fatalf("status=%d calls=%d; response was not a sanitized typed error", w.Code, calls)
			}
			if w.Header().Get("Content-Type") != "application/json" || logs.Len() != 0 {
				t.Fatal("credential inspection exposed headers or logs")
			}
		})
	}
}

func TestProxyPreservesCredentialFreeRawResponses(t *testing.T) {
	for _, body := range []string{
		"vendor response", "", string([]byte{0, 255, 1, 254}),
		`{"token":"first","token":"second","number":1e10000}`,
		`{"number":1234567890123456789012345678901234567890.0000000000001}`,
		`"` + proxyUnicodeSpelling("synthetic-proxy-credential-only-7b8", false) + `"`,
		`"` + proxyUnicodeSpelling("Synthetic-proxy-credential-only-7b9", true) + `"`,
		`{"broken":,"token":"safe"}`,
	} {
		t.Run(fmt.Sprintf("body-%x", []byte(body)), func(t *testing.T) {
			h, _, _ := proxyHarness(t, func(*http.Request) (*http.Response, error) { return proxyResponse(200, body), nil })
			w := proxyCall(h, `{"method":"GET","path":"/ok"}`)
			if w.Code != 200 || w.Body.String() != body || w.Header().Get("Content-Type") != "application/octet-stream" {
				t.Fatal("credential-free raw bytes changed")
			}
		})
	}
}

func TestProxyProductionTransport(t *testing.T) {
	h := New(nil, nil)
	transport, ok := h.transport.(*http.Transport)
	if !ok || transport.Proxy != nil || transport.DialContext == nil || !transport.DisableCompression || !transport.DisableKeepAlives {
		t.Fatal("unguarded/default transport")
	}
	for _, host := range []string{"127.0.0.1:1", "169.254.169.254:80", "10.0.0.1:1"} {
		conn, err := transport.DialContext(context.Background(), "tcp", host)
		if conn != nil {
			conn.Close()
		}
		if err == nil || !strings.Contains(err.Error(), "not allowed") {
			t.Fatalf("unguarded address %s: %v", host, err)
		}
	}
}

// The operator's limits on tool calls hold here: a call over one is not sent, and
// each call that was let in ends with whether it was sent.
func TestProxyAsksTheLimits(t *testing.T) {
	for _, tc := range []struct {
		name   string
		raw    string
		change func(*mcp.AuthOverride)
		trip   error
		status int
		sent   bool // there was a connection to the vendor
	}{
		{name: "answered", raw: `{"method":"GET","path":"/items"}`, status: 200, sent: true},
		{name: "the vendor does not answer", raw: `{"method":"GET","path":"/items"}`, trip: errors.New("reset"), status: 502, sent: true},
		{name: "the vendor refuses the connection", raw: `{"method":"GET","path":"/items"}`, trip: syscall.ECONNREFUSED, status: 502},
		{name: "refused before it is sent", raw: `{"method":"GET","path":"/items"}`, status: 409,
			change: func(a *mcp.AuthOverride) { a.Check = func(context.Context) error { return errors.New("revoked") } }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ended := []bool{}
			h, _, auth := proxyHarness(t, func(r *http.Request) (*http.Response, error) {
				if len(ended) != 0 {
					t.Error("the place was free while the call ran")
				}
				if tc.sent {
					httptrace.ContextClientTrace(r.Context()).GotConn(httptrace.GotConnInfo{})
				}
				if tc.trip != nil {
					return nil, tc.trip
				}
				return proxyResponse(200, `{}`), nil
			})
			auth.Admit = func(context.Context) (*mcp.AuthOverride, func(bool), *mcp.Denial) {
				return auth, func(sent bool) { ended = append(ended, sent) }, nil
			}
			if tc.change != nil {
				tc.change(auth)
			}
			if w := proxyCall(h, tc.raw); w.Code != tc.status {
				t.Fatalf("status %d %s, want %d", w.Code, w.Body, tc.status)
			}
			if len(ended) != 1 || ended[0] != tc.sent {
				t.Fatalf("ended %v, want one end with %v", ended, tc.sent)
			}
		})
	}
	t.Run("the count over a real connection", func(t *testing.T) {
		vendor := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = io.WriteString(w, `{}`) }))
		vendor.Config.MaxHeaderBytes = 8 << 10
		vendor.Start()
		counts := func(body, header string) bool {
			h, _, auth := proxyHarness(t, func(r *http.Request) (*http.Response, error) {
				r.URL.Scheme, r.URL.Host = "http", strings.TrimPrefix(vendor.URL, "http://")
				return (&http.Transport{DisableKeepAlives: true}).RoundTrip(r)
			})
			ended := []bool{}
			auth.Admit = func(context.Context) (*mcp.AuthOverride, func(bool), *mcp.Denial) {
				return auth, func(sent bool) { ended = append(ended, sent) }, nil
			}
			proxyCall(h, `{"method":"POST","path":"/items","headers":{"X-Note":"`+header+`"},"body":"`+body+`"}`)
			if len(ended) != 1 {
				t.Fatalf("ended %d times, want once", len(ended))
			}
			return ended[0]
		}
		if !counts("", "short") {
			t.Error("an answered call does not count")
		}
		for range 10 { // the vendor answers without reading the body
			if !counts(strings.Repeat("x", 1000<<10), "short") {
				t.Fatal("a call that was answered before its body was written does not count")
			}
			if !counts("", strings.Repeat("x", 900<<10)) {
				t.Fatal("a call whose headers the vendor refused does not count")
			}
		}
		vendor.Close()
		if counts("", "short") {
			t.Error("a call whose connection was refused counts")
		}
	})
	t.Run("without a credential", func(t *testing.T) {
		h, _, auth := proxyHarness(t, func(*http.Request) (*http.Response, error) {
			t.Error("a call without a credential was sent")
			return nil, errors.New("not reached")
		})
		auth.Admit = func(context.Context) (*mcp.AuthOverride, func(bool), *mcp.Denial) {
			return nil, nil, &mcp.Denial{HTTPStatus: 409, Code: "connector_not_connected"}
		}
		if w := proxyCall(h, `{"method":"GET","path":"/items"}`); w.Code != 409 || strings.TrimSpace(w.Body.String()) != `{"error":{"code":"connector_not_connected"}}` {
			t.Fatalf("status %d %s, want 409 connector_not_connected", w.Code, w.Body)
		}
	})
	t.Run("over a limit", func(t *testing.T) {
		h, _, auth := proxyHarness(t, func(*http.Request) (*http.Response, error) {
			t.Error("a call over a limit was sent")
			return nil, errors.New("not reached")
		})
		auth.Admit = func(context.Context) (*mcp.AuthOverride, func(bool), *mcp.Denial) {
			return nil, nil, &mcp.Denial{Code: "tool_rate_limited", Metadata: map[string]any{"retry_after_s": 7}}
		}
		w := proxyCall(h, `{"method":"GET","path":"/items"}`)
		if w.Code != http.StatusTooManyRequests || w.Header().Get("Retry-After") != "7" || strings.TrimSpace(w.Body.String()) != `{"error":{"code":"tool_rate_limited"}}` {
			t.Fatalf("status %d, Retry-After %q, body %s", w.Code, w.Header().Get("Retry-After"), w.Body)
		}
	})
}

// The search for the credential in a large answer is work, so it has its turn.
func TestProxySearchesALargeAnswerInItsTurn(t *testing.T) {
	for body, want := range map[string]int{strings.Repeat("a", 200<<10): 1, "short": 0} {
		h, _, _ := proxyHarness(t, func(*http.Request) (*http.Response, error) { return proxyResponse(200, body), nil })
		turns := 0
		r := httptest.NewRequest("POST", "/v1/connectors/mine/proxy", strings.NewReader(`{"method":"GET","path":"/ok"}`))
		w := httptest.NewRecorder()
		h.Serve(w, r.WithContext(answers.WithTurns(r.Context(), func(int) func() { turns++; return func() {} })), "mine")
		if w.Code != 200 || w.Body.String() != body || turns != want {
			t.Errorf("%d bytes: status %d, %d turns, want %d", len(body), w.Code, turns, want)
		}
	}
}

// A connection that ends while the search waits for its turn gives no answer.
func TestProxyAsksForTheConnectionAfterTheTurn(t *testing.T) {
	body, revoked := strings.Repeat("a", 200<<10), false
	h, _, auth := proxyHarness(t, func(*http.Request) (*http.Response, error) { return proxyResponse(200, body), nil })
	auth.Check = func(context.Context) error {
		if revoked {
			return errors.New("revoked")
		}
		return nil
	}
	r := httptest.NewRequest("POST", "/v1/connectors/mine/proxy", strings.NewReader(`{"method":"GET","path":"/ok"}`))
	w := httptest.NewRecorder()
	h.Serve(w, r.WithContext(answers.WithTurns(r.Context(), func(int) func() { revoked = true; return func() {} })), "mine")
	if w.Code != 409 || strings.Contains(w.Body.String(), "aaaa") {
		t.Errorf("status %d, %d bytes", w.Code, w.Body.Len())
	}
}
