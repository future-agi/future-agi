package main

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
)

func TestAdminHandlerBearerTokenAuth(t *testing.T) {
	writer, err := chwriter.New(chwriter.Config{URL: "http://127.0.0.1:1", DeadLetterFile: t.TempDir() + "/dl.jsonl"})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	handler := adminHandlerWithToken(writer, nil, nil, nil, "collector-secret-token")

	for _, path := range []string{"/healthz", "/metrics"} {
		t.Run("missing token "+path, func(t *testing.T) {
			rec := httptest.NewRecorder()
			handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
			if rec.Code != http.StatusUnauthorized {
				t.Fatalf("GET %s without token: got %d, want 401", path, rec.Code)
			}
			if rec.Header().Get("WWW-Authenticate") != "Bearer" {
				t.Fatalf("GET %s without token: missing WWW-Authenticate: Bearer", path)
			}
		})

		t.Run("wrong token "+path, func(t *testing.T) {
			rec := httptest.NewRecorder()
			req := httptest.NewRequest(http.MethodGet, path, nil)
			req.Header.Set("Authorization", "Bearer wrong-token")
			handler.ServeHTTP(rec, req)
			if rec.Code != http.StatusUnauthorized {
				t.Fatalf("GET %s with wrong token: got %d, want 401", path, rec.Code)
			}
		})

		t.Run("valid token "+path, func(t *testing.T) {
			rec := httptest.NewRecorder()
			req := httptest.NewRequest(http.MethodGet, path, nil)
			req.Header.Set("Authorization", "Bearer collector-secret-token")
			handler.ServeHTTP(rec, req)
			if rec.Code != http.StatusOK {
				t.Fatalf("GET %s with valid token: got %d, want 200", path, rec.Code)
			}
		})
	}
}
