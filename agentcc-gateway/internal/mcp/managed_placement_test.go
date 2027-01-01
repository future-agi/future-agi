package mcp

import (
	"context"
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
