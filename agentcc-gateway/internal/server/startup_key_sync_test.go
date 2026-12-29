package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestServerBeforeFirstKeySyncReturnsGatewayStartingWithRetryAfter(t *testing.T) {
	const (
		validKey   = "sk-agentcc-server-valid-001"
		unknownKey = "sk-agentcc-server-unknown-999"
	)

	modes := []struct {
		name      string
		buildKeys func(cfg *config.Config) *auth.KeyStore
	}{
		{
			name: "control-plane key store",
			buildKeys: func(cfg *config.Config) *auth.KeyStore {
				return auth.NewKeyStore(cfg.Auth, cfg.ControlPlane.SyncsKeys())
			},
		},
		{
			name: "server-created key store",
			buildKeys: func(*config.Config) *auth.KeyStore {
				return nil
			},
		},
	}

	for _, tc := range modes {
		t.Run(tc.name, func(t *testing.T) {
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.ControlPlane = config.ControlPlaneConfig{
				URL:           "http://app.invalid",
				SyncOnStartup: true,
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			ks := tc.buildKeys(cfg)
			engine := pipeline.NewEngine()
			if ks != nil {
				engine = pipeline.NewEngine(authplugin.New(ks, true))
			}
			srv := New(cfg, "", registry, engine, ks, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil)
			releaseTestServer(t, srv)
			readyEpoch733(srv)
			srv.ready.Store(true)

			do := func(method, path string, headers map[string]string) *httptest.ResponseRecorder {
				var body io.Reader
				if method == http.MethodPost {
					body = strings.NewReader(`{}`)
				}
				req := httptest.NewRequest(method, path, body)
				for k, v := range headers {
					req.Header.Set(k, v)
				}
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)
				return w
			}

			// Before the first key sync: /healthz is 200, /readyz is 503.
			if w := do(http.MethodGet, "/healthz", nil); w.Code != http.StatusOK {
				t.Fatalf("/healthz before sync = %d, want 200", w.Code)
			}
			if w := do(http.MethodGet, "/readyz", nil); w.Code != http.StatusServiceUnavailable {
				t.Fatalf("/readyz before sync = %d, want 503", w.Code)
			}

			// Before the first key sync: a request with a key not yet synced
			// gets 503 gateway_starting with Retry-After, not 401 invalid_api_key.
			before := do(http.MethodGet, "/v1/models", map[string]string{"Authorization": "Bearer " + validKey})
			if before.Code != http.StatusServiceUnavailable {
				t.Fatalf("GET /v1/models before sync: status = %d, want 503; body: %s", before.Code, before.Body.String())
			}
			if secs, err := strconv.Atoi(before.Header().Get("Retry-After")); err != nil || secs <= 0 {
				t.Fatalf("GET /v1/models before sync: Retry-After = %q, want positive integer", before.Header().Get("Retry-After"))
			}
			var errResp models.ErrorResponse
			if err := json.Unmarshal(before.Body.Bytes(), &errResp); err != nil {
				t.Fatalf("unmarshal 503 body %q: %v", before.Body.String(), err)
			}
			if errResp.Error.Code != "gateway_starting" {
				t.Fatalf("error.code = %q, want gateway_starting", errResp.Error.Code)
			}

			// Anthropic Messages path returns 503 gateway_starting with Retry-After too.
			beforeMsg := do(http.MethodPost, "/v1/messages", map[string]string{"x-api-key": validKey})
			if beforeMsg.Code != http.StatusServiceUnavailable {
				t.Fatalf("POST /v1/messages before sync: status = %d, want 503; body: %s", beforeMsg.Code, beforeMsg.Body.String())
			}
			if secs, err := strconv.Atoi(beforeMsg.Header().Get("Retry-After")); err != nil || secs <= 0 {
				t.Fatalf("POST /v1/messages before sync: Retry-After = %q, want positive integer", beforeMsg.Header().Get("Retry-After"))
			}
			if !strings.Contains(beforeMsg.Body.String(), `"code":"gateway_starting"`) {
				t.Fatalf("POST /v1/messages before sync: body %s missing gateway_starting code", beforeMsg.Body.String())
			}

			// Missing key still returns 401 before sync.
			missing := do(http.MethodGet, "/v1/models", nil)
			if missing.Code != http.StatusUnauthorized || !strings.Contains(missing.Body.String(), `"code":"invalid_api_key"`) {
				t.Fatalf("missing key before sync = %d %s, want 401 invalid_api_key", missing.Code, missing.Body.String())
			}

			// Complete the first key sync with validKey.
			srv.keyStore.SyncFromHashes([]auth.SyncedKey{{
				ID:       "key_synced_srv",
				Name:     "synced",
				KeyHash:  auth.HashKey(validKey),
				Metadata: map[string]string{"org_id": "org-1", "user_id": "01234567-89ab-4cde-8fab-0123456789ab"},
			}})
			if err := loadOrgConfigs(t, srv.TenantStore, noOrgConfigs); err != nil {
				t.Fatal(err)
			}

			if w := do(http.MethodGet, "/readyz", nil); w.Code != http.StatusOK {
				t.Fatalf("/readyz after sync = %d, want 200", w.Code)
			}

			// After sync, the synced valid key passes.
			valid := do(http.MethodGet, "/v1/models", map[string]string{"Authorization": "Bearer " + validKey})
			if valid.Code != http.StatusOK {
				t.Fatalf("synced valid key after sync: status = %d, want 200; body: %s", valid.Code, valid.Body.String())
			}

			// After sync, a truly unknown key gets 401 invalid_api_key without Retry-After.
			unknown := do(http.MethodGet, "/v1/models", map[string]string{"Authorization": "Bearer " + unknownKey})
			if unknown.Code != http.StatusUnauthorized {
				t.Fatalf("unknown key after sync: status = %d, want 401; body: %s", unknown.Code, unknown.Body.String())
			}
			if unknown.Header().Get("Retry-After") != "" {
				t.Fatalf("unknown key after sync: Retry-After = %q, want empty", unknown.Header().Get("Retry-After"))
			}
			var unauthResp models.ErrorResponse
			if err := json.Unmarshal(unknown.Body.Bytes(), &unauthResp); err != nil {
				t.Fatalf("unmarshal 401 body %q: %v", unknown.Body.String(), err)
			}
			if unauthResp.Error.Code != "invalid_api_key" {
				t.Fatalf("unknown key after sync: error.code = %q, want invalid_api_key", unauthResp.Error.Code)
			}
		})
	}
}

func TestRealtimeHandlerBeforeFirstKeySyncReturnsGatewayStarting(t *testing.T) {
	const (
		validKey   = "sk-agentcc-realtime-valid-001"
		unknownKey = "sk-agentcc-realtime-unknown-999"
	)
	ks := auth.NewKeyStore(config.AuthConfig{Enabled: true}, true)
	rh := NewRealtimeHandler(nil, nil, ks, realtimeHandlerConfig{})

	reqBefore := httptest.NewRequest(http.MethodGet, "/v1/realtime?model=test", nil)
	reqBefore.Header.Set("Authorization", "Bearer "+validKey)
	before := httptest.NewRecorder()
	rh.HandleRealtime(before, reqBefore)
	if before.Code != http.StatusServiceUnavailable {
		t.Fatalf("direct realtime before sync: status = %d, want 503; body: %s", before.Code, before.Body.String())
	}
	if secs, err := strconv.Atoi(before.Header().Get("Retry-After")); err != nil || secs <= 0 {
		t.Fatalf("direct realtime before sync: Retry-After = %q, want positive integer", before.Header().Get("Retry-After"))
	}
	if !strings.Contains(before.Body.String(), `"code":"gateway_starting"`) {
		t.Fatalf("direct realtime before sync: body %s missing gateway_starting", before.Body.String())
	}

	ks.SyncFromHashes([]auth.SyncedKey{{
		ID:       "key_rt_1",
		KeyHash:  auth.HashKey(validKey),
		Metadata: map[string]string{"org_id": "org-1", "user_id": "01234567-89ab-4cde-8fab-0123456789ab"},
	}})

	reqAfter := httptest.NewRequest(http.MethodGet, "/v1/realtime?model=test", nil)
	reqAfter.Header.Set("Authorization", "Bearer "+unknownKey)
	after := httptest.NewRecorder()
	rh.HandleRealtime(after, reqAfter)
	if after.Code != http.StatusUnauthorized {
		t.Fatalf("direct realtime unknown key after sync: status = %d, want 401; body: %s", after.Code, after.Body.String())
	}
}
