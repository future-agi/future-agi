package server

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func edgeCacheTestServer(t *testing.T) (*Server, *auth.KeyStore, *dialectUpstream) {
	t.Helper()
	up := &dialectUpstream{reply: "edge cached reply"}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost && r.URL.Path == "/v1/completions" {
			up.mu.Lock()
			up.calls++
			up.mu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprint(w, `{"id":"cmpl-1","object":"text_completion","model":"gpt-5.5","choices":[{"text":"edge cached reply","index":0,"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}`)
			return
		}
		up.ServeHTTP(w, r)
	}))
	t.Cleanup(upstream.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "org-a", Key: "sk-agentcc-edge-a", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "org-edge-a"}},
		{Name: "org-b", Key: "sk-agentcc-edge-b", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "org-edge-b"}},
		{Name: "org-off", Key: "sk-agentcc-edge-off", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "org-edge-off"}},
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   upstream.URL,
		APIKey:    "k",
		APIFormat: "openai",
		Models:    []string{"gpt-5.5"},
	}

	store := tenant.NewStore()
	store.Set("org-edge-a", &tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true}})
	store.Set("org-edge-b", &tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true}})
	store.Set("org-edge-off", &tenant.OrgConfig{})

	providersRegistry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	cachePlugin := cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute)
	cachePlugin.SetEdgeHandler(cacheplugin.NewEdgeCacheHandler(config.CacheEdgeConfig{
		Enabled:    true,
		DefaultTTL: 300,
	}))
	engine := pipeline.NewEngine(authplugin.New(keys, true), cachePlugin)
	srv := New(cfg, "", providersRegistry, engine, keys, nil, nil, nil, testModelDBPtr(), store, nil)
	srv.ready.Store(true)
	return srv, keys, up
}

func TestEdgeCacheHeadersAndAuthenticatedConditional304(t *testing.T) {
	srv, keys, up := edgeCacheTestServer(t)

	send := func(path, key, body string, extraHeaders map[string]string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		if key != "" {
			req.Header.Set("Authorization", "Bearer "+key)
		}
		for k, v := range extraHeaders {
			req.Header.Set(k, v)
		}
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	const chatBody = `{"model":"gpt-5.5","messages":[{"role":"user","content":"hello edge"}]}`

	// 1. Authenticated Org A request receives edge cache headers and an org-scoped ETag.
	w1 := send("/v1/chat/completions", "sk-agentcc-edge-a", chatBody, nil)
	if w1.Code != http.StatusOK {
		t.Fatalf("org A prime: status = %d, want 200: %s", w1.Code, w1.Body.String())
	}
	etagA := w1.Header().Get("ETag")
	if etagA == "" {
		t.Fatal("expected non-empty ETag on cacheable response")
	}
	if got := w1.Header().Get("Cache-Control"); got != "public, max-age=300" {
		t.Fatalf("Cache-Control = %q, want %q", got, "public, max-age=300")
	}
	if !strings.Contains(strings.ToLower(strings.Join(w1.Header().Values("Vary"), ",")), "authorization") {
		t.Fatalf("Vary = %v, want Authorization", w1.Header().Values("Vary"))
	}
	if up.served() != 1 {
		t.Fatalf("upstream calls = %d, want 1", up.served())
	}

	// 2. Same Org A conditional request returns 304 Not Modified without calling upstream.
	w2 := send("/v1/chat/completions", "sk-agentcc-edge-a", chatBody, map[string]string{"If-None-Match": etagA})
	if w2.Code != http.StatusNotModified {
		t.Fatalf("org A conditional: status = %d, want 304: %s", w2.Code, w2.Body.String())
	}
	if w2.Body.Len() != 0 {
		t.Fatalf("304 response must have empty body, got %q", w2.Body.String())
	}
	if got := w2.Header().Get("ETag"); got != etagA {
		t.Fatalf("304 ETag = %q, want %q", got, etagA)
	}
	if up.served() != 1 {
		t.Fatalf("upstream calls after 304 = %d, want 1", up.served())
	}

	// 3. Force-refresh bypasses 304 and calls upstream.
	wRefresh := send("/v1/chat/completions", "sk-agentcc-edge-a", chatBody, map[string]string{
		"If-None-Match":                 etagA,
		"x-agentcc-cache-force-refresh": "true",
	})
	if wRefresh.Code != http.StatusOK || up.served() != 2 {
		t.Fatalf("force refresh: status=%d calls=%d, want 200 and 2 calls", wRefresh.Code, up.served())
	}

	// 4. Unauthenticated conditional request with Org A's ETag is rejected with 401.
	wUnauth := send("/v1/chat/completions", "", chatBody, map[string]string{"If-None-Match": etagA})
	if wUnauth.Code != http.StatusUnauthorized {
		t.Fatalf("unauthenticated conditional: status = %d, want 401", wUnauth.Code)
	}

	// 5. Org B sending Org A's ETag misses conditional validation and receives a distinct ETag.
	wB := send("/v1/chat/completions", "sk-agentcc-edge-b", chatBody, map[string]string{"If-None-Match": etagA})
	if wB.Code != http.StatusOK {
		t.Fatalf("org B with org A ETag: status = %d, want 200: %s", wB.Code, wB.Body.String())
	}
	etagB := wB.Header().Get("ETag")
	if etagB == "" || etagB == etagA {
		t.Fatalf("org B ETag = %q, want distinct non-empty ETag from org A (%q)", etagB, etagA)
	}

	// 6. Org with caching disabled gets neither public Cache-Control nor ETag, and no 304.
	wOff := send("/v1/chat/completions", "sk-agentcc-edge-off", chatBody, map[string]string{
		"If-None-Match":      etagA,
		"x-agentcc-metadata": `{"edge_cache_control":"public, max-age=999","edge_cache_etag":"\"forged\""}`,
	})
	if wOff.Code != http.StatusOK {
		t.Fatalf("org cache disabled: status = %d, want 200: %s", wOff.Code, wOff.Body.String())
	}
	if got := wOff.Header().Get("Cache-Control"); got != "" {
		t.Fatalf("org cache disabled Cache-Control = %q, want empty", got)
	}
	if got := wOff.Header().Get("ETag"); got != "" {
		t.Fatalf("org cache disabled ETag = %q, want empty", got)
	}

	// 7. Revoked Org A key sending Org A's valid ETag is rejected with 401 before cache lookup.
	keyA := keys.Lookup("sk-agentcc-edge-a")
	if keyA == nil || !keys.Revoke(keyA.ID) {
		t.Fatal("failed to revoke org A key")
	}
	wRevoked := send("/v1/chat/completions", "sk-agentcc-edge-a", chatBody, map[string]string{"If-None-Match": etagA})
	if wRevoked.Code != http.StatusUnauthorized {
		t.Fatalf("revoked key conditional: status = %d, want 401: %s", wRevoked.Code, wRevoked.Body.String())
	}
}

func TestEdgeCacheConditional304AcrossCachedRoutes(t *testing.T) {
	srv, _, up := edgeCacheTestServer(t)

	routes := []struct {
		name string
		path string
		body string
	}{
		{"completions", "/v1/completions", `{"model":"gpt-5.5","prompt":"hello completions"}`},
		{"messages", "/v1/messages", `{"model":"gpt-5.5","max_tokens":16,"messages":[{"role":"user","content":"hello messages"}]}`},
		{"genai", "/v1beta/models/gpt-5.5:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hello genai"}]}]}`},
	}

	for _, rt := range routes {
		t.Run(rt.name, func(t *testing.T) {
			before := up.served()
			req1 := httptest.NewRequest(http.MethodPost, rt.path, strings.NewReader(rt.body))
			req1.Header.Set("Content-Type", "application/json")
			req1.Header.Set("Authorization", "Bearer sk-agentcc-edge-a")
			req1.Header.Set("anthropic-version", "2023-06-01")
			w1 := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w1, req1)
			if w1.Code != http.StatusOK {
				t.Fatalf("%s prime: status = %d, want 200: %s", rt.name, w1.Code, w1.Body.String())
			}
			etag := w1.Header().Get("ETag")
			if etag == "" {
				t.Fatalf("%s prime: expected non-empty ETag", rt.name)
			}
			afterPrime := up.served()
			if afterPrime != before+1 {
				t.Fatalf("%s prime: upstream calls = %d, want %d", rt.name, afterPrime, before+1)
			}

			req2 := httptest.NewRequest(http.MethodPost, rt.path, strings.NewReader(rt.body))
			req2.Header.Set("Content-Type", "application/json")
			req2.Header.Set("Authorization", "Bearer sk-agentcc-edge-a")
			req2.Header.Set("anthropic-version", "2023-06-01")
			req2.Header.Set("If-None-Match", etag)
			w2 := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w2, req2)
			if w2.Code != http.StatusNotModified {
				t.Fatalf("%s conditional: status = %d, want 304: %s", rt.name, w2.Code, w2.Body.String())
			}
			if w2.Body.Len() != 0 {
				t.Fatalf("%s conditional 304 must have empty body", rt.name)
			}
			if up.served() != afterPrime {
				t.Fatalf("%s conditional called upstream: afterPrime=%d now=%d", rt.name, afterPrime, up.served())
			}
		})
	}
}

func TestIsBlockedMetadataKeyEdgeCacheFamily(t *testing.T) {
	blocked := []string{
		"edge_cache", "edge_cache_control", "edge_cache_vary", "edge_cache_etag", "if_none_match",
		"EDGE_CACHE_CONTROL", "If_None_Match",
	}
	for _, k := range blocked {
		if !isBlockedMetadataKey(k) {
			t.Errorf("%q is writable by callers but the server owns it", k)
		}
	}
	if isBlockedMetadataKey("edge_cache_opt_in") {
		t.Error("edge_cache_opt_in is a caller option and must not be blocked")
	}
}
