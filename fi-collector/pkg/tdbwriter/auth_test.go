package tdbwriter

import (
	"context"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// The key travels as a bearer token, and only there: TrajectDB reads X-API-Key
// before Authorization, so a second header could override the first.
func TestWriterSendsTheKeyInOneHeader(t *testing.T) {
	keyFile := filepath.Join(t.TempDir(), "key")
	write := func(s string) {
		t.Helper()
		if err := os.WriteFile(keyFile, []byte(s), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	write("file-v1\n")
	var got http.Header
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got = r.Header.Clone()
		_, _ = w.Write([]byte("OK 1\n"))
	}))
	defer srv.Close()
	insert := func(cfg Config) error {
		t.Helper()
		cfg.URL, cfg.DeadLetterFile, cfg.MaxRetries = srv.URL, filepath.Join(t.TempDir(), "dl.jsonl"), 1
		cfg.InitialBackoff = 1
		w, err := New(cfg)
		if err != nil {
			t.Fatal(err)
		}
		defer w.Close()
		return w.Insert(context.Background(), []map[string]any{{"id": "a"}})
	}
	for _, tc := range []struct {
		name string
		cfg  Config
		want string
	}{
		{"no key", Config{}, ""},
		{"key", Config{APIKey: " static "}, "Bearer static"},
		{"file wins", Config{APIKey: "static", APIKeyFile: keyFile}, "Bearer file-v1"},
	} {
		got = nil
		if err := insert(tc.cfg); err != nil {
			t.Fatalf("%s: %v", tc.name, err)
		}
		if a := got.Get("Authorization"); a != tc.want {
			t.Errorf("%s: Authorization %q, want %q", tc.name, a, tc.want)
		}
		for _, h := range []string{"X-Api-Key", "X-Trajectdb-Key", "X-Trajectdb-User"} {
			if got.Get(h) != "" {
				t.Errorf("%s: header %s sent too", tc.name, h)
			}
		}
	}

	// A rotated file applies to the next request of a running writer.
	w, err := New(Config{URL: srv.URL, APIKeyFile: keyFile, DeadLetterFile: filepath.Join(t.TempDir(), "dl.jsonl"), MaxRetries: 1, InitialBackoff: 1})
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	for _, key := range []string{"file-v2", "file-v3"} {
		write("  " + key + " \n")
		if err := w.Insert(context.Background(), []map[string]any{{"id": "a"}}); err != nil {
			t.Fatal(err)
		}
		if a := got.Get("Authorization"); a != "Bearer "+key {
			t.Fatalf("Authorization %q after rotation, want %s", a, key)
		}
	}

	// An unusable key file fails the insert; its content is never in the error.
	write(" \n")
	if err := w.Insert(context.Background(), []map[string]any{{"id": "a"}}); err == nil || !strings.Contains(err.Error(), "api_key_file is empty") {
		t.Fatalf("empty key file: %v", err)
	}
	if err := os.Remove(keyFile); err != nil {
		t.Fatal(err)
	}
	if err := w.Insert(context.Background(), []map[string]any{{"id": "a"}}); err == nil || strings.Contains(err.Error(), "file-v3") {
		t.Fatalf("missing key file: %v", err)
	}
}
