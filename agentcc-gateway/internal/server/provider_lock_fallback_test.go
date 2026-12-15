package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func newProviderLockFallbackServer(t *testing.T, modelFallbacks map[string][]string) (*Server, *atomic.Int64, *atomic.Int64, *atomic.Int64) {
	t.Helper()
	var xModelACalls, xModelBCalls, yCalls atomic.Int64

	providerX := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.WriteHeader(http.StatusOK)
			return
		}
		var req struct {
			Model string `json:"model"`
		}
		_ = json.NewDecoder(r.Body).Decode(&req)
		if req.Model == "model-a" {
			xModelACalls.Add(1)
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = w.Write([]byte(`{"error":{"message":"model-a overloaded","type":"server_error"}}`))
			return
		}
		xModelBCalls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"id": fmt.Sprintf("chatcmpl-x-%s", req.Model), "object": "chat.completion", "created": 1700000000, "model": req.Model,
			"choices": []any{map[string]any{"index": 0, "finish_reason": "stop",
				"message": map[string]string{"role": "assistant", "content": "served-by-provider-x-" + req.Model}}},
			"usage": map[string]int{"prompt_tokens": 4, "completion_tokens": 4, "total_tokens": 8},
		})
	}))
	t.Cleanup(providerX.Close)

	providerY := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.WriteHeader(http.StatusOK)
			return
		}
		yCalls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"id": "chatcmpl-y", "object": "chat.completion", "created": 1700000000, "model": "model-y",
			"choices": []any{map[string]any{"index": 0, "finish_reason": "stop",
				"message": map[string]string{"role": "assistant", "content": "served-by-provider-y"}}},
			"usage": map[string]int{"prompt_tokens": 4, "completion_tokens": 4, "total_tokens": 8},
		})
	}))
	t.Cleanup(providerY.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "lock-test", Key: "sk-agentcc-lock-fb", Owner: "o", KeyType: "internal", Metadata: map[string]string{"org_id": "org-lock-fb"}},
	}
	cfg.Providers = map[string]config.ProviderConfig{
		"provx": {BaseURL: providerX.URL, APIKey: "dummy-x", APIFormat: "openai", Models: []string{"model-a", "model-b"}},
		"provy": {BaseURL: providerY.URL, APIKey: "dummy-y", APIFormat: "openai", Models: []string{"model-a", "model-y"}},
	}
	cfg.Routing.ProviderLock = config.ProviderLockConfig{Enabled: true}
	cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2}
	cfg.Routing.ModelFallbacks = modelFallbacks

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	ks := auth.NewKeyStore(cfg.Auth)
	tenants := tenant.NewStore()
	tenants.Set("org-lock-fb", &tenant.OrgConfig{})
	engine := pipeline.NewEngine(authplugin.New(ks, true))

	srv := New(cfg, "", registry, engine, ks, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, &xModelACalls, &xModelBCalls, &yCalls
}

func TestProviderLockSameProviderFallbackSucceedsAndCrossProviderRefused(t *testing.T) {
	t.Run("same-provider model fallback succeeds under provider lock", func(t *testing.T) {
		srv, xA, xB, yCalls := newProviderLockFallbackServer(t, map[string][]string{
			"model-a": {"model-b"},
		})
		body, _ := json.Marshal(map[string]any{
			"model":    "model-a",
			"messages": []map[string]string{{"role": "user", "content": "hi"}},
		})
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer sk-agentcc-lock-fb")
		req.Header.Set("X-Agentcc-Provider-Lock", "provx")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)

		if w.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", w.Code, w.Body.String())
		}
		if !strings.Contains(w.Body.String(), "served-by-provider-x-model-b") {
			t.Fatalf("body = %s, want fallback to provx model-b", w.Body.String())
		}
		if xA.Load() != 1 || xB.Load() != 1 {
			t.Fatalf("provx calls: model-a=%d model-b=%d, want 1/1", xA.Load(), xB.Load())
		}
		if yCalls.Load() != 0 {
			t.Fatalf("provy called %d times under provx lock, want 0", yCalls.Load())
		}
	})

	t.Run("cross-provider model fallback refused under provider lock", func(t *testing.T) {
		srv, xA, xB, yCalls := newProviderLockFallbackServer(t, map[string][]string{
			"model-a": {"model-y"},
		})
		body, _ := json.Marshal(map[string]any{
			"model":    "model-a",
			"messages": []map[string]string{{"role": "user", "content": "hi"}},
		})
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer sk-agentcc-lock-fb")
		req.Header.Set("X-Agentcc-Provider-Lock", "provx")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)

		if w.Code == http.StatusOK {
			t.Fatalf("expected error when only cross-provider fallback exists under lock, got 200: %s", w.Body.String())
		}
		if xA.Load() != 1 || xB.Load() != 0 {
			t.Fatalf("provx calls: model-a=%d model-b=%d, want 1/0", xA.Load(), xB.Load())
		}
		if yCalls.Load() != 0 {
			t.Fatalf("provy called %d times under provx lock, want 0", yCalls.Load())
		}
	})

	t.Run("no user-configured fallback does not fail over to another provider", func(t *testing.T) {
		srv, xA, xB, yCalls := newProviderLockFallbackServer(t, nil)
		body, _ := json.Marshal(map[string]any{
			"model":    "model-a",
			"messages": []map[string]string{{"role": "user", "content": "hi"}},
		})
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer sk-agentcc-lock-fb")
		req.Header.Set("X-Agentcc-Provider-Lock", "provx")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)

		if w.Code != http.StatusBadGateway || !strings.Contains(w.Body.String(), `"code":"provider_503"`) {
			t.Fatalf("status = %d, want 502 provider_503 from locked provx; body=%s", w.Code, w.Body.String())
		}
		if xA.Load() != 1 || xB.Load() != 0 || yCalls.Load() != 0 {
			t.Fatalf("calls xA=%d xB=%d y=%d, want 1/0/0", xA.Load(), xB.Load(), yCalls.Load())
		}
	})
}
