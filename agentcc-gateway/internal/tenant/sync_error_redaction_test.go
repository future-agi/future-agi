package tenant

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestControlPlaneSyncErrorBodiesAreRedacted(t *testing.T) {
	const marker = "sk-test-tenant-0123456789abcdef"
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusBadGateway)
		_, _ = w.Write([]byte(`{"detail":"upstream ` + marker + `"}`))
	}))
	defer srv.Close()

	t.Run("org_sync", func(t *testing.T) {
		store := NewStore()
		err := SyncFromControlPlane(context.Background(), srv.URL, "adm", store)
		if err == nil {
			t.Fatal("expected error, got nil")
		}
		if strings.Contains(err.Error(), marker) {
			t.Fatalf("error leaked credential: %s", err)
		}
		if !strings.Contains(err.Error(), "REDACTED") {
			t.Fatalf("expected REDACTED in error: %s", err)
		}
	})

	t.Run("spend_sync", func(t *testing.T) {
		_, err := SyncSpendFromControlPlane(context.Background(), srv.URL, "adm", "daily")
		if err == nil {
			t.Fatal("expected error, got nil")
		}
		if strings.Contains(err.Error(), marker) {
			t.Fatalf("error leaked credential: %s", err)
		}
		if !strings.Contains(err.Error(), "REDACTED") {
			t.Fatalf("expected REDACTED in error: %s", err)
		}
	})
}
