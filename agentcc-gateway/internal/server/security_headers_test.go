package server

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

// The security headers wrap the whole chain: responses written by the router
// (404) and by the key check (401) carry them, and HSTS follows the scheme
// the proxy in front reports.
func TestSecurityHeadersOnGatewayResponses(t *testing.T) {
	srv := newKeyAuthRouteServer(t)
	for _, tc := range []struct {
		path  string
		proto string
		want  int
		hsts  string
	}{
		{"/future-route", "", http.StatusNotFound, ""},
		{"/v1/future-route", "", http.StatusUnauthorized, ""},
		{"/v1/models", "", http.StatusUnauthorized, ""},
		{"/future-route", "https", http.StatusNotFound, "max-age=31536000"},
		{"/v1/models", "https", http.StatusUnauthorized, "max-age=31536000"},
		{"/v1/models", "http", http.StatusUnauthorized, ""},
	} {
		request := httptest.NewRequest(http.MethodGet, tc.path, nil)
		if tc.proto != "" {
			request.Header.Set("X-Forwarded-Proto", tc.proto)
		}
		response := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(response, request)

		if response.Code != tc.want {
			t.Errorf("GET %s (proto %q): got %d, want %d: %s", tc.path, tc.proto, response.Code, tc.want, response.Body.String())
		}
		h := response.Header()
		if h.Get("X-Content-Type-Options") != "nosniff" || h.Get("X-Frame-Options") != "DENY" ||
			h.Get("Referrer-Policy") != "no-referrer" || h.Get("Content-Security-Policy") != "default-src 'none'; frame-ancestors 'none'" {
			t.Errorf("GET %s (proto %q): security headers missing: %v", tc.path, tc.proto, h)
		}
		if got := h.Get("Strict-Transport-Security"); got != tc.hsts {
			t.Errorf("GET %s (proto %q): Strict-Transport-Security = %q, want %q", tc.path, tc.proto, got, tc.hsts)
		}
	}
}
