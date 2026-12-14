package auth

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestSyncKeysErrorBodyIsRedacted(t *testing.T) {
	const marker = "sk-test-sync-0123456789abcdef"
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusBadGateway)
		_, _ = w.Write([]byte(`{"detail":"upstream ` + marker + `"}`))
	}))
	defer srv.Close()

	ks := NewKeyStore(config.AuthConfig{})
	err := SyncKeysFromControlPlane(context.Background(), srv.URL, "adm", ks)
	if err == nil {
		t.Fatal("expected error, got nil")
	}
	msg := err.Error()
	if strings.Contains(msg, marker) {
		t.Fatalf("error leaked credential: %s", msg)
	}
	if !strings.Contains(msg, "REDACTED") {
		t.Fatalf("expected REDACTED in error: %s", msg)
	}
}
