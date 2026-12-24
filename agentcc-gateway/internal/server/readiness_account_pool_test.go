package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// OME-1510: In hosted/cloud mode, /readyz must fail with 503 and a reason when
// the vault master key is missing, with GATEWAY_POOL_MASTER_KEY named on the
// admin's /-/health only, and succeed once a valid master key and durable
// store path are configured.
func TestOME1510_ReadyzFailsExplicitlyWhenPoolMasterKeyMissingInHostedMode(t *testing.T) {
	t.Setenv("CLOUD_DEPLOYMENT", "US")
	t.Setenv("GATEWAY_POOL_MASTER_KEY", "")
	t.Setenv("GATEWAY_POOL_STORE_PATH", "")

	cfg := config.DefaultConfig()
	cfg.Admin.Token = budgetHoldAdminToken
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), auth.NewKeyStore(cfg.Auth), nil, nil, nil, testModelDBPtr(), nil, nil)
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
	if strings.Contains(w.Body.String(), "GATEWAY_POOL_MASTER_KEY") {
		t.Fatalf("/readyz = %s, want the reason without the error's text", w.Body)
	}
	health := holdServe(srv, http.MethodGet, "/-/health", budgetHoldAdminToken)
	if health.Code != http.StatusOK || !strings.Contains(health.Body.String(), "GATEWAY_POOL_MASTER_KEY") {
		t.Fatalf("/-/health = %d %s, want explicit mention of GATEWAY_POOL_MASTER_KEY", health.Code, health.Body)
	}

	// With a strong master key and durable store path, /readyz passes.
	t.Setenv("GATEWAY_POOL_MASTER_KEY", "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
	t.Setenv("GATEWAY_POOL_STORE_PATH", filepath.Join(t.TempDir(), "pools.json"))

	srvOK := New(cfg, "", registry, pipeline.NewEngine(), auth.NewKeyStore(cfg.Auth), nil, nil, nil, testModelDBPtr(), nil, nil)
	defer srvOK.asyncWorker.Stop()
	readyEpoch733(srvOK)
	srvOK.ready.Store(true)

	w2 := httptest.NewRecorder()
	srvOK.httpServer.Handler.ServeHTTP(w2, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if w2.Code != http.StatusOK {
		t.Fatalf("/readyz with valid master key + store = %d %s, want 200", w2.Code, w2.Body.String())
	}
}
