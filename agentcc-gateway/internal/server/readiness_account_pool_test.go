package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// OME-1510: In hosted/cloud mode, /readyz must fail with 503 and an explicit
// reason naming GATEWAY_POOL_MASTER_KEY when the vault master key is missing,
// and succeed once a valid master key and durable store path are configured.
func TestOME1510_ReadyzFailsExplicitlyWhenPoolMasterKeyMissingInHostedMode(t *testing.T) {
	t.Setenv("CLOUD_DEPLOYMENT", "US")
	t.Setenv("GATEWAY_POOL_MASTER_KEY", "")
	t.Setenv("GATEWAY_POOL_STORE_PATH", "")

	cfg := config.DefaultConfig()
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	defer srv.asyncWorker.Stop()
	srv.ready.Store(true)

	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if w.Code != http.StatusServiceUnavailable {
		t.Fatalf("/readyz without GATEWAY_POOL_MASTER_KEY = %d %s, want 503", w.Code, w.Body.String())
	}
	var body map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatalf("decode /readyz body: %v (%s)", err, w.Body.String())
	}
	if body["reason"] != "account_pool_vault_unavailable" {
		t.Fatalf("reason = %v, want account_pool_vault_unavailable", body["reason"])
	}
	detail, _ := body["detail"].(string)
	if !strings.Contains(detail, "GATEWAY_POOL_MASTER_KEY") {
		t.Fatalf("detail = %q, want explicit mention of GATEWAY_POOL_MASTER_KEY", detail)
	}

	// With a strong master key and durable store path, /readyz passes.
	t.Setenv("GATEWAY_POOL_MASTER_KEY", "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	t.Setenv("GATEWAY_POOL_STORE_PATH", filepath.Join(t.TempDir(), "pools.json"))

	srvOK := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	defer srvOK.asyncWorker.Stop()
	srvOK.ready.Store(true)

	w2 := httptest.NewRecorder()
	srvOK.httpServer.Handler.ServeHTTP(w2, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if w2.Code != http.StatusOK {
		t.Fatalf("/readyz with valid master key + store = %d %s, want 200", w2.Code, w2.Body.String())
	}
}
