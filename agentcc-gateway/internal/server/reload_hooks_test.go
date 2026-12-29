package server

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// RED: a registered OnConfigReload hook runs with the new config after a
// reload is applied, and does not run when the reload is refused.
func TestOnConfigReloadHookRunsAfterAnAppliedReload(t *testing.T) {
	srv, _ := modelPricesGateway(t, false, modelPricesConfigAuth)
	path := filepath.Join(t.TempDir(), "config.yaml")
	write := func(strategy string) {
		t.Helper()
		text := fmt.Sprintf("admin:\n  token: %s\nrouting:\n  default_strategy: %s\n", r7ConfigAdmin, strategy)
		if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	reload := func() int {
		req := httptest.NewRequest(http.MethodPost, "/-/reload", nil)
		req.Header.Set("Authorization", "Bearer "+r7ConfigAdmin)
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w.Code
	}
	var seen []string
	srv.OnConfigReload(func(c *config.Config) { seen = append(seen, c.Routing.DefaultStrategy) })
	srv.configPath = path
	write("least-latency")
	if code := reload(); code != http.StatusOK || len(seen) != 1 || seen[0] != "least-latency" {
		t.Fatalf("applied reload: code %d, hook saw %v", code, seen)
	}
	if err := os.WriteFile(path, []byte("routing: [not, a, map"), 0o600); err != nil {
		t.Fatal(err)
	}
	if code := reload(); code == http.StatusOK || len(seen) != 1 {
		t.Fatalf("refused reload: code %d, hook saw %v", code, seen)
	}
}
