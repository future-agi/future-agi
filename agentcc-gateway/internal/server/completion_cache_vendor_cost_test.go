package server

import (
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
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A /v1/completions cache hit serves another request's answer: the charge
// that request's upstream stated (a Perplexity-style cost object, a string
// is_byok) is withheld, as on a chat cache hit.
func TestCompletionCacheHitWithholdsTheStoredVendorCost(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/v1/completions" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"cmpl-1","object":"text_completion","created":1,"model":"gpt-4o",
"choices":[{"index":0,"text":"cached","finish_reason":"stop","logprobs":null}],
"usage":{"prompt_tokens":5,"completion_tokens":4,"total_tokens":9,"cost":{"currency":"USD","total_cost":0.0054},"is_byok":"yes"}}`))
	}))
	t.Cleanup(upstream.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "cache-completion", Key: cacheScopeKeyA, KeyType: "internal",
		Metadata: map[string]string{"org_id": cacheScopeOrgA},
	}}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: upstream.URL, APIKey: "dummy", APIFormat: "openai", Models: []string{"gpt-4o"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	tenants := tenant.NewStore()
	tenants.Set(cacheScopeOrgA, &tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true}})
	keys := auth.NewKeyStore(cfg.Auth)
	mdb := testModelDBPtr()
	engine := pipeline.NewEngine(authplugin.New(keys, true),
		cacheplugin.NewFromStore(cache.NewStore(10), time.Minute),
		costplugin.New(true, mdb.Load, tenants, nil))
	srv := New(cfg, "", registry, engine, keys, nil, nil, nil, mdb, tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	const body = `{"model":"gpt-4o","prompt":"cached prompt","max_tokens":16,"temperature":0}`
	if w := postCompletionCache(t, srv, "/v1/completions", body, nil); w.Code != http.StatusOK {
		t.Fatalf("miss: status %d: %s", w.Code, w.Body.String())
	}
	w := postCompletionCache(t, srv, "/v1/completions", body, nil)
	if w.Code != http.StatusOK || !strings.HasPrefix(w.Header().Get("x-agentcc-cache"), "hit") {
		t.Fatalf("second request: status %d cache %q, want a hit: %s", w.Code, w.Header().Get("x-agentcc-cache"), w.Body.String())
	}
	if out := w.Body.String(); strings.Contains(out, "total_cost") || strings.Contains(out, "is_byok") {
		t.Errorf("cache hit body carries the stored upstream charge: %s", out)
	}
}
