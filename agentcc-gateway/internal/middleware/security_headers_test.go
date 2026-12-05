package middleware

import (
	"crypto/tls"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

var wantSecurityHeaders = map[string]string{
	"X-Content-Type-Options":  "nosniff",
	"X-Frame-Options":         "DENY",
	"Referrer-Policy":         "no-referrer",
	"Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
}

func defaultSecurityHeaders() config.SecurityHeadersConfig {
	return config.SecurityHeadersConfig{HSTSMaxAge: 365 * 24 * time.Hour}
}

func assertSecurityHeaders(t *testing.T, h http.Header) {
	t.Helper()
	for name, want := range wantSecurityHeaders {
		if got := h.Values(name); len(got) != 1 || got[0] != want {
			t.Errorf("%s = %q, want exactly %q", name, got, want)
		}
	}
}

func TestSecurityHeaders_OnEveryResponse(t *testing.T) {
	tests := []struct {
		name    string
		handler http.HandlerFunc
		want    int
	}{
		{"ok", func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(http.StatusOK)
		}, http.StatusOK},
		{"not found", func(w http.ResponseWriter, r *http.Request) {
			http.NotFound(w, r)
		}, http.StatusNotFound},
		{"stream", func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte("data: {}\n\n"))
			w.(http.Flusher).Flush()
			_, _ = w.Write([]byte("data: [DONE]\n\n"))
		}, http.StatusOK},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			handler := SecurityHeaders(defaultSecurityHeaders())(tt.handler)
			req := httptest.NewRequest("GET", "/v1/chat/completions", nil)
			rec := httptest.NewRecorder()
			handler.ServeHTTP(rec, req)

			if rec.Code != tt.want {
				t.Fatalf("status = %d, want %d", rec.Code, tt.want)
			}
			assertSecurityHeaders(t, rec.Header())
			if tt.name == "stream" && !rec.Flushed {
				t.Error("the stream was not flushed through the middleware")
			}
		})
	}
}

func TestSecurityHeaders_HSTSOnlyOverHTTPS(t *testing.T) {
	const want = "max-age=31536000"
	tests := []struct {
		name  string
		tls   bool
		proto string // X-Forwarded-Proto; empty: not sent
		hsts  bool
	}{
		{"plain http", false, "", false},
		{"TLS listener", true, "", true},
		{"proxy https", false, "https", true},
		{"proxy https first of a list", false, "HTTPS, http", true},
		{"proxy http", false, "http", false},
		{"proxy http first of a list", false, "http, https", false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			handler := SecurityHeaders(defaultSecurityHeaders())(okHandler())
			req := httptest.NewRequest("GET", "/v1/models", nil)
			if tt.tls {
				req.TLS = &tls.ConnectionState{}
			}
			if tt.proto != "" {
				req.Header.Set("X-Forwarded-Proto", tt.proto)
			}
			rec := httptest.NewRecorder()
			handler.ServeHTTP(rec, req)

			got := rec.Header().Get("Strict-Transport-Security")
			if tt.hsts && got != want {
				t.Errorf("Strict-Transport-Security = %q, want %q", got, want)
			}
			if !tt.hsts && got != "" {
				t.Errorf("Strict-Transport-Security = %q, want none", got)
			}
			assertSecurityHeaders(t, rec.Header())
		})
	}
}

func TestSecurityHeaders_HSTSDirectives(t *testing.T) {
	tests := []struct {
		name string
		cfg  config.SecurityHeadersConfig
		want string
	}{
		{"max-age only", config.SecurityHeadersConfig{HSTSMaxAge: 180 * 24 * time.Hour}, "max-age=15552000"},
		{"include subdomains", config.SecurityHeadersConfig{HSTSMaxAge: 365 * 24 * time.Hour, HSTSIncludeSubdomains: true}, "max-age=31536000; includeSubDomains"},
		{"preload", config.SecurityHeadersConfig{HSTSMaxAge: 2 * 365 * 24 * time.Hour, HSTSIncludeSubdomains: true, HSTSPreload: true}, "max-age=63072000; includeSubDomains; preload"},
		// Under a second would render max-age=0, which clears the policy.
		{"under a second", config.SecurityHeadersConfig{HSTSMaxAge: 500 * time.Millisecond}, ""},
		{"zero", config.SecurityHeadersConfig{HSTSMaxAge: 0}, ""},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			handler := SecurityHeaders(tt.cfg)(okHandler())
			req := httptest.NewRequest("GET", "/v1/models", nil)
			req.TLS = &tls.ConnectionState{}
			rec := httptest.NewRecorder()
			handler.ServeHTTP(rec, req)

			if got := rec.Header().Get("Strict-Transport-Security"); got != tt.want {
				t.Errorf("Strict-Transport-Security = %q, want %q", got, tt.want)
			}
			assertSecurityHeaders(t, rec.Header())
		})
	}
}

func TestSecurityHeaders_Disabled(t *testing.T) {
	off := false
	cfg := defaultSecurityHeaders()
	cfg.Enabled = &off
	handler := SecurityHeaders(cfg)(okHandler())
	req := httptest.NewRequest("GET", "/v1/models", nil)
	req.TLS = &tls.ConnectionState{}
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)

	for _, name := range []string{"X-Content-Type-Options", "X-Frame-Options", "Referrer-Policy", "Content-Security-Policy", "Strict-Transport-Security"} {
		if got := rec.Header().Get(name); got != "" {
			t.Errorf("%s = %q with the headers off, want none", name, got)
		}
	}
}

// A handler that sets one of the headers keeps a single value: its own.
func TestSecurityHeaders_HandlerValueKept(t *testing.T) {
	handler := SecurityHeaders(defaultSecurityHeaders())(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("Referrer-Policy", "same-origin")
		w.WriteHeader(http.StatusOK)
	}))
	req := httptest.NewRequest("GET", "/v1/videos/content", nil)
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)

	if got := rec.Header().Values("X-Content-Type-Options"); len(got) != 1 || got[0] != "nosniff" {
		t.Errorf("X-Content-Type-Options = %q, want one nosniff", got)
	}
	if got := rec.Header().Values("Referrer-Policy"); len(got) != 1 || got[0] != "same-origin" {
		t.Errorf("Referrer-Policy = %q, want the handler's same-origin", got)
	}
}
