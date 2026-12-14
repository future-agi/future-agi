package auth

import (
	"context"
	"errors"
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
	// The key sync error carries no control-plane body at all (KeySyncError
	// keeps only a reason and a status class), which is stricter than
	// redacting the body: check it names the failure without the body.
	var syncErr *KeySyncError
	if !errors.As(err, &syncErr) {
		t.Fatalf("expected *KeySyncError, got %T: %s", err, msg)
	}
	if syncErr.Reason() != "http_status" || syncErr.StatusClass() != "5xx" {
		t.Fatalf("error = %s, want reason=http_status status_class=5xx", msg)
	}
	if strings.Contains(msg, "upstream") {
		t.Fatalf("error carries the control-plane body: %s", msg)
	}
}
