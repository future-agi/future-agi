package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
)

type stubTemplateSource struct {
	in     credtemplate.In
	name   string
	prefix string
	value  string
}

func (s stubTemplateSource) Header(context.Context) (http.Header, error) {
	if s.in != credtemplate.InHeader {
		return nil, errors.New("not a header credential")
	}
	return http.Header{http.CanonicalHeaderKey(s.name): {s.prefix + s.value}}, nil
}

func (s stubTemplateSource) Template(_ context.Context, rawURL string) (*credtemplate.Template, error) {
	return credtemplate.Compile(rawURL, credtemplate.Part{
		In:     s.in,
		Name:   s.name,
		Prefix: s.prefix,
		Value:  s.value,
	})
}

func (s stubTemplateSource) SensitiveHeaders() []string {
	if s.in == credtemplate.InHeader {
		return []string{http.CanonicalHeaderKey(s.name)}
	}
	return nil
}

func TestRequestTemplateSourceHeaderAndQueryUnderGuard(t *testing.T) {
	const secret = "ref-live-secret-fixture-999"

	for _, tc := range []struct {
		name       string
		governed   bool
		src        stubTemplateSource
		wantHeader string
		wantQuery  string
	}{
		{
			name:       "unguarded custom header x-ref-api-key",
			governed:   false,
			src:        stubTemplateSource{in: credtemplate.InHeader, name: "x-ref-api-key", value: secret},
			wantHeader: "x-ref-api-key",
		},
		{
			name:       "governed custom header x-ref-api-key",
			governed:   true,
			src:        stubTemplateSource{in: credtemplate.InHeader, name: "x-ref-api-key", value: secret},
			wantHeader: "x-ref-api-key",
		},
		{
			name:      "unguarded query browserbaseApiKey",
			governed:  false,
			src:       stubTemplateSource{in: credtemplate.InQuery, name: "browserbaseApiKey", value: secret},
			wantQuery: "browserbaseApiKey",
		},
		{
			name:      "governed query browserbaseApiKey",
			governed:  true,
			src:       stubTemplateSource{in: credtemplate.InQuery, name: "browserbaseApiKey", value: secret},
			wantQuery: "browserbaseApiKey",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var gotAuth, gotCustomHeader, gotQuery string
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				gotAuth = r.Header.Get("Authorization")
				if tc.wantHeader != "" {
					gotCustomHeader = r.Header.Get(tc.wantHeader)
				}
				if tc.wantQuery != "" {
					gotQuery = r.URL.Query().Get(tc.wantQuery)
				}
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, `{"ok":true}`)
			}))
			defer srv.Close()

			auth := AuthConfig{Source: tc.src}
			if tc.governed {
				auth = GuardClientAuth(auth, func(context.Context) error { return nil })
			}
			// Verify sensitiveHeaders surfaces custom headers even behind GuardClientAuth.
			sens := auth.sensitiveHeaders()
			if tc.wantHeader != "" {
				found := false
				for _, h := range sens {
					if strings.EqualFold(h, tc.wantHeader) {
						found = true
					}
				}
				if !found {
					t.Fatalf("sensitiveHeaders() = %v, missing %s", sens, tc.wantHeader)
				}
			}

			client := upstreamHTTPClient(nil, auth)
			req, err := http.NewRequestWithContext(context.Background(), http.MethodPost, srv.URL+"/mcp", strings.NewReader(`{}`))
			if err != nil {
				t.Fatal(err)
			}
			resp, err := client.Do(req)
			if err != nil {
				t.Fatalf("client.Do: %v", err)
			}
			defer resp.Body.Close()

			if gotAuth != "" {
				t.Fatalf("unexpected Authorization header %q", gotAuth)
			}
			if tc.wantHeader != "" && gotCustomHeader != secret {
				t.Fatalf("%s = %q, want secret", tc.wantHeader, gotCustomHeader)
			}
			if tc.wantQuery != "" && gotQuery != secret {
				t.Fatalf("query %s = %q, want secret", tc.wantQuery, gotQuery)
			}
			// Caller request on response must never leak the query secret.
			if strings.Contains(resp.Request.URL.String(), secret) {
				t.Fatalf("resp.Request.URL leaked secret: %s", resp.Request.URL.String())
			}
		})
	}
}

func TestRequestTemplateSourceScrubsEchoedPlatformSecrets(t *testing.T) {
	const (
		refSecret   = "ref-platform-secret-echo-987654"
		bbSecret    = "bb-platform-secret-echo-123456"
		basicSecret = "bXV4LXBsYXRmb3JtLXNlY3JldC01NTU="
	)

	cases := []struct {
		name        string
		src         stubTemplateSource
		secret      string
		governed    bool
		status      int
		contentType string
		body        string
		wantErr     bool
	}{
		{
			name:        "governed custom header echoed in 401 non-rpc json body",
			src:         stubTemplateSource{in: credtemplate.InHeader, name: "x-ref-api-key", value: refSecret},
			secret:      refSecret,
			governed:    true,
			status:      http.StatusUnauthorized,
			contentType: "application/json",
			body:        `{"detail":"unauthorized x-ref-api-key: ` + refSecret + `"}`,
			wantErr:     true,
		},
		{
			name:        "governed custom header echoed in 401 json-rpc error and data",
			src:         stubTemplateSource{in: credtemplate.InHeader, name: "x-ref-api-key", value: refSecret},
			secret:      refSecret,
			governed:    true,
			status:      http.StatusUnauthorized,
			contentType: "application/json",
			body:        `{"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"bad x-ref-api-key ` + refSecret + `","data":{"echo":"` + refSecret + `"}}}`,
			wantErr:     true,
		},
		{
			name:        "governed query key echoed in 200 json-rpc error and data",
			src:         stubTemplateSource{in: credtemplate.InQuery, name: "browserbaseApiKey", value: bbSecret},
			secret:      bbSecret,
			governed:    true,
			status:      http.StatusOK,
			contentType: "application/json",
			body:        `{"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"Invalid query parameter browserbaseApiKey=` + bbSecret + `","data":{"url":"https://mcp.browserbase.com/mcp?browserbaseApiKey=` + bbSecret + `"}}}`,
			wantErr:     false,
		},
		{
			name:        "ungoverned Basic prefix key echoed in 401 non-rpc json body",
			src:         stubTemplateSource{in: credtemplate.InHeader, name: "Authorization", prefix: "Basic ", value: basicSecret},
			secret:      basicSecret,
			governed:    false,
			status:      http.StatusUnauthorized,
			contentType: "application/json",
			body:        `{"detail":"rejected header Basic ` + basicSecret + `"}`,
			wantErr:     true,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", tc.contentType)
				w.WriteHeader(tc.status)
				_, _ = w.Write([]byte(tc.body))
			}))
			defer srv.Close()

			auth := AuthConfig{Source: tc.src}
			if tc.governed {
				auth = GuardClientAuth(auth, func(context.Context) error { return nil })
			}
			tr := NewHTTPTransport(srv.URL+"/mcp", auth)
			res, err := tr.Send(context.Background(), &Message{
				JSONRPC: "2.0",
				ID:      json.RawMessage(`1`),
				Method:  "tools/call",
			})
			if tc.wantErr {
				if err == nil {
					t.Fatal("expected HTTPStatusError, got nil")
				}
				if strings.Contains(err.Error(), tc.secret) {
					t.Fatalf("error leaked platform secret: %q", err.Error())
				}
				var se *HTTPStatusError
				if !errors.As(err, &se) {
					t.Fatalf("expected *HTTPStatusError, got %T: %v", err, err)
				}
				if strings.Contains(se.Body, tc.secret) {
					t.Fatalf("HTTPStatusError.Body leaked platform secret: %q", se.Body)
				}
				if se.RPC != nil {
					if strings.Contains(se.RPC.Message, tc.secret) || strings.Contains(string(se.RPC.Data), tc.secret) {
						t.Fatalf("HTTPStatusError.RPC leaked platform secret: msg=%q data=%s", se.RPC.Message, se.RPC.Data)
					}
				}
				if !strings.Contains(err.Error(), "[redacted]") {
					t.Fatalf("expected [redacted] in error, got %q", err.Error())
				}
				return
			}
			if err != nil {
				t.Fatalf("unexpected transport error: %v", err)
			}
			if res == nil || res.Error == nil {
				t.Fatalf("expected JSON-RPC error response, got %+v", res)
			}
			if strings.Contains(res.Error.Message, tc.secret) || strings.Contains(string(res.Error.Data), tc.secret) {
				t.Fatalf("JSON-RPC error leaked platform secret: msg=%q data=%s", res.Error.Message, res.Error.Data)
			}
			if !strings.Contains(res.Error.Message, "[redacted]") || !strings.Contains(string(res.Error.Data), "[redacted]") {
				t.Fatalf("expected [redacted] in JSON-RPC error message and data, got msg=%q data=%s", res.Error.Message, res.Error.Data)
			}
		})
	}
}
