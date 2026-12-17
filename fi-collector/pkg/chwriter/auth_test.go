package chwriter

import (
	"context"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

func TestWriterAuthModeValidation(t *testing.T) {
	if _, err := New(Config{URL: "http://127.0.0.1:8123", AuthMode: "kerberos"}); err == nil {
		t.Fatal("expected error for unsupported auth_mode")
	}
	if _, err := New(Config{URL: "http://127.0.0.1:8123", AuthMode: "token"}); err == nil {
		t.Fatal("expected error when auth_mode=token without token_file")
	}
}

func TestWriterTokenFileAuthAndRotation(t *testing.T) {
	dir := t.TempDir()
	tokenFile := filepath.Join(dir, "ch-token")
	if err := os.WriteFile(tokenFile, []byte("token-v1\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	var mu sync.Mutex
	var gotUsers []string
	var gotPasswords []string
	var gotAuthHeaders []string

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		u, p, ok := r.BasicAuth()
		if ok {
			gotUsers = append(gotUsers, u)
			gotPasswords = append(gotPasswords, p)
		}
		gotAuthHeaders = append(gotAuthHeaders, r.Header.Get("Authorization"))
		mu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	w, err := New(Config{
		URL:            srv.URL,
		Username:       "collector",
		AuthMode:       "token",
		TokenFile:      tokenFile,
		DeadLetterFile: filepath.Join(dir, "dlq.jsonl"),
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}

	if status, err := w.doRequest(context.Background(), srv.URL, []byte("{}\n")); err != nil || status != http.StatusOK {
		t.Fatalf("first doRequest = (%d, %v), want (200, nil)", status, err)
	}

	// Rotate the token file on disk and verify the next request picks it up.
	if err := os.WriteFile(tokenFile, []byte("  token-v2 \n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if status, err := w.doRequest(context.Background(), srv.URL, []byte("{}\n")); err != nil || status != http.StatusOK {
		t.Fatalf("second doRequest = (%d, %v), want (200, nil)", status, err)
	}

	mu.Lock()
	if len(gotPasswords) != 2 || gotUsers[0] != "collector" || gotPasswords[0] != "token-v1" || gotPasswords[1] != "token-v2" {
		mu.Unlock()
		t.Fatalf("basic auth seen = users=%v passwords=%v, want collector + [token-v1 token-v2]", gotUsers, gotPasswords)
	}
	mu.Unlock()

	// Empty username in token mode sends Authorization: Bearer <token>.
	wBearer, err := New(Config{
		URL:            srv.URL,
		AuthMode:       "token",
		TokenFile:      tokenFile,
		DeadLetterFile: filepath.Join(dir, "dlq-bearer.jsonl"),
	})
	if err != nil {
		t.Fatalf("New bearer: %v", err)
	}
	if status, err := wBearer.doRequest(context.Background(), srv.URL, []byte("{}\n")); err != nil || status != http.StatusOK {
		t.Fatalf("bearer doRequest = (%d, %v), want (200, nil)", status, err)
	}
	mu.Lock()
	lastAuthHeader := gotAuthHeaders[len(gotAuthHeaders)-1]
	mu.Unlock()
	if lastAuthHeader != "Bearer token-v2" {
		t.Fatalf("bearer header = %q, want %q", lastAuthHeader, "Bearer token-v2")
	}

	// Missing token file returns error without leaking any secret.
	if err := os.Remove(tokenFile); err != nil {
		t.Fatal(err)
	}
	_, err = w.doRequest(context.Background(), srv.URL, []byte("{}\n"))
	if err == nil || strings.Contains(err.Error(), "token-v2") {
		t.Fatalf("expected missing token file error without secret, got %v", err)
	}
}
