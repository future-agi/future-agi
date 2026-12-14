package main

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestWithAdminAuthDisabledPassesThrough(t *testing.T) {
	called := false
	inner := http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		called = true
		rw.WriteHeader(http.StatusOK)
	})
	h := withAdminAuth(inner, "")
	req := httptest.NewRequest(http.MethodGet, "/metrics", nil)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if !called || rec.Code != http.StatusOK {
		t.Fatalf("expected passthrough 200 when token unset, got called=%v code=%d", called, rec.Code)
	}
}

func TestWithAdminAuthEnforcesBearerToken(t *testing.T) {
	const token = "collector-admin-secret-token"
	inner := http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		rw.WriteHeader(http.StatusOK)
		_, _ = rw.Write([]byte("ok"))
	})
	h := withAdminAuth(inner, token)

	for _, tc := range []struct {
		name   string
		path   string
		header string
		want   int
	}{
		{"missing_healthz", "/healthz", "", http.StatusUnauthorized},
		{"missing_metrics", "/metrics", "", http.StatusUnauthorized},
		{"wrong_scheme", "/metrics", "Basic " + token, http.StatusUnauthorized},
		{"wrong_token", "/metrics", "Bearer wrong-token", http.StatusUnauthorized},
		{"valid_healthz", "/healthz", "Bearer " + token, http.StatusOK},
		{"valid_metrics", "/metrics", "bearer " + token, http.StatusOK},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodGet, tc.path, nil)
			if tc.header != "" {
				req.Header.Set("Authorization", tc.header)
			}
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, req)
			if rec.Code != tc.want {
				t.Fatalf("got status %d, want %d", rec.Code, tc.want)
			}
			if tc.want == http.StatusUnauthorized && rec.Header().Get("WWW-Authenticate") != "Bearer" {
				t.Fatalf("expected WWW-Authenticate: Bearer, got %q", rec.Header().Get("WWW-Authenticate"))
			}
		})
	}
}
