package server

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A BYOK key over org providers with failover on (on_timeout, codes
// 429-504): the primary's model_timeouts entry bounds each failover attempt
// and each stream start, so a slow primary, a slow stream start and an
// upstream 503 are all served by the model fallback.
func TestModelFallback_BYOKFailoverTimeoutAnd503(t *testing.T) {
	t.Parallel()

	for _, mode := range []string{"timeout_nonstream", "timeout_stream", "upstream_503", "slow_fallback"} {
		t.Run(mode, func(t *testing.T) {
			var primaryHits atomic.Int32
			var fallbackHits atomic.Int32

			primarySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				primaryHits.Add(1)
				if mode == "upstream_503" || mode == "slow_fallback" {
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusServiceUnavailable)
					_, _ = w.Write([]byte(`{"error":{"message":"primary down","type":"server_error","code":503}}`))
					return
				}
				// A slow primary that does answer: without opus's own 35ms
				// timeout on each attempt it would serve the request.
				select {
				case <-time.After(400 * time.Millisecond):
				case <-r.Context().Done():
					return
				}
				if mode == "timeout_stream" {
					w.Header().Set("Content-Type", "text/event-stream")
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(`data: {"id":"chatcmpl-slow","object":"chat.completion.chunk","model":"opus","choices":[{"index":0,"delta":{"role":"assistant","content":"slow"},"finish_reason":"stop"}]}` + "\n\n" + "data: [DONE]\n\n"))
					return
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"id":"chatcmpl-slow","object":"chat.completion","model":"opus","choices":[{"index":0,"message":{"role":"assistant","content":"slow"},"finish_reason":"stop"}]}`))
			}))
			defer primarySrv.Close()

			fallbackSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				fallbackHits.Add(1)
				if mode == "slow_fallback" {
					select {
					case <-time.After(400 * time.Millisecond):
					case <-r.Context().Done():
						return
					}
				}
				if mode == "timeout_stream" {
					w.Header().Set("Content-Type", "text/event-stream")
					w.WriteHeader(http.StatusOK)
					sse := `data: {"id":"chatcmpl-fb","object":"chat.completion.chunk","model":"openai/gpt-4o-mini","choices":[{"index":0,"delta":{"role":"assistant","content":"ok"},"finish_reason":null}]}` + "\n\n" +
						`data: {"id":"chatcmpl-fb","object":"chat.completion.chunk","model":"openai/gpt-4o-mini","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}` + "\n\n" +
						"data: [DONE]\n\n"
					_, _ = w.Write([]byte(sse))
					return
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"id":"chatcmpl-fb","object":"chat.completion","model":"openai/gpt-4o-mini","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`))
			}))
			defer fallbackSrv.Close()

			tenantStore := tenant.NewStore()
			tenantStore.Set("org-byok-fb", &tenant.OrgConfig{
				Providers: map[string]*tenant.ProviderConfig{
					"slowbyok": {
						Enabled:   true,
						APIKey:    "sk-primary-test",
						APIFormat: "openai",
						Models:    []string{"opus"},
					},
					"fastbyok": {
						Enabled:   true,
						APIKey:    "sk-fallback-test",
						APIFormat: "openai",
						Models:    []string{"openai/gpt-4o-mini"},
					},
				},
				Routing: &tenant.RoutingConfig{
					FallbackEnabled: true,
					ModelFallbacks: map[string][]string{
						"opus": {"openai/gpt-4o-mini"},
					},
					ModelTimeouts: map[string]string{
						"opus":               "35ms",
						"openai/gpt-4o-mini": "2s",
					},
					Failover: &tenant.FailoverConfig{
						Enabled:       true,
						OnTimeout:     true,
						OnStatusCodes: []int{429, 500, 502, 503, 504},
					},
				},
			})

			if mode == "slow_fallback" {
				cfg := tenantStore.Get("org-byok-fb")
				cfg.Routing.ModelTimeouts["openai/gpt-4o-mini"] = "35ms"
				tenantStore.Set("org-byok-fb", cfg)
			}

			orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{"slowbyok": {BaseURL: primarySrv.URL + "/v1", APIFormat: "openai"}, "fastbyok": {BaseURL: fallbackSrv.URL + "/v1", APIFormat: "openai"}}, false)
			reg, err := providers.NewRegistry(config.DefaultConfig())
			if err != nil {
				t.Fatalf("NewRegistry: %v", err)
			}
			keyStore := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
			k, rawKey := keyStore.Create("key-byok-fb", "owner", nil, nil, map[string]string{"org_id": "org-byok-fb"}, "off")
			if k == nil {
				t.Fatal("Create key failed")
			}
			k.KeyType = "byok"

			engine := pipeline.NewEngine(authplugin.New(keyStore, true))
			cbReg := routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)
			h := NewHandlers(
				reg,
				engine,
				1<<20,
				5*time.Second,
				10*time.Second,
				nil,
				nil,
				nil,
				routing.NewHealthMonitor(routing.NewLatencyTracker(0.2), cbReg),
				nil,
				nil,
				nil,
				nil,
				config.StreamingGuardrailConfig{},
				nil,
				tenantStore,
				orgCache,
				keyStore,
			)

			payload := `{"model":"opus","messages":[{"role":"user","content":"hello"}]}`
			if mode == "timeout_stream" {
				payload = `{"model":"opus","stream":true,"messages":[{"role":"user","content":"hello"}]}`
			}
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(payload))
			req.Header.Set("Authorization", "Bearer "+rawKey)
			rec := httptest.NewRecorder()
			h.ChatCompletion(rec, req)

			if mode == "slow_fallback" {
				// The fallback's own timeout cuts it, and no model is left.
				if rec.Code == http.StatusOK || fallbackHits.Load() < 1 {
					t.Fatalf("status = %d after %d fallback calls, want the fallback cut by its timeout; body = %s", rec.Code, fallbackHits.Load(), rec.Body)
				}
				return
			}
			if rec.Code != http.StatusOK {
				t.Fatalf("%s: status = %d, want 200; body = %s", mode, rec.Code, rec.Body.String())
			}
			if primaryHits.Load() < 1 || fallbackHits.Load() < 1 {
				t.Fatalf("%s: primaryHits=%d fallbackHits=%d, want >=1 each", mode, primaryHits.Load(), fallbackHits.Load())
			}
			if !strings.Contains(rec.Header().Get("x-agentcc-model-used"), "gpt-4o-mini") {
				t.Errorf("%s: x-agentcc-model-used = %q, want gpt-4o-mini", mode, rec.Header().Get("x-agentcc-model-used"))
			}
		})
	}
}
