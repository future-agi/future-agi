package server

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/edge"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// dynamicOutputPhraseGuardrail blocks any non-streaming response whose assistant
// text contains the configured phrase. Tests tighten it after caching to prove
// edge revalidation inspects cached responses before answering 304.
type dynamicOutputPhraseGuardrail struct {
	mu     sync.RWMutex
	phrase string
}

func (g *dynamicOutputPhraseGuardrail) Name() string            { return "output_phrase_block" }
func (g *dynamicOutputPhraseGuardrail) Stage() guardrails.Stage { return guardrails.StagePost }
func (g *dynamicOutputPhraseGuardrail) SetPhrase(p string) {
	g.mu.Lock()
	g.phrase = p
	g.mu.Unlock()
}
func (g *dynamicOutputPhraseGuardrail) Check(_ context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	g.mu.RLock()
	phrase := g.phrase
	g.mu.RUnlock()
	if phrase == "" || input == nil || input.Response == nil {
		return &guardrails.CheckResult{Pass: true, Score: 0}
	}
	for _, ch := range input.Response.Choices {
		if strings.Contains(strings.ToLower(string(ch.Message.Content)), strings.ToLower(phrase)) {
			return &guardrails.CheckResult{
				Pass:    false,
				Score:   1.0,
				Action:  guardrails.ActionBlock,
				Message: "output matched tightened rule",
			}
		}
	}
	return &guardrails.CheckResult{Pass: true, Score: 0}
}

func edgeCacheTestServerWithOptions(t *testing.T, enableFailover bool) (*Server, *auth.KeyStore, *dialectUpstream, *dynamicOutputPhraseGuardrail) {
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
		{Name: "org-a-1", Key: "sk-agentcc-edge-a", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "org-edge-a"}},
		{Name: "org-a-2", Key: "sk-agentcc-edge-a2", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "org-edge-a"}},
		{Name: "org-b", Key: "sk-agentcc-edge-b", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "org-edge-b"}},
		{Name: "org-off", Key: "sk-agentcc-edge-off", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "org-edge-off"}},
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   upstream.URL,
		APIKey:    "k",
		APIFormat: "openai",
		Models:    []string{"gpt-5.5"},
	}
	cfg.Providers["anthropic"] = config.ProviderConfig{
		BaseURL:   upstream.URL,
		APIKey:    "k",
		APIFormat: "anthropic",
		Models:    []string{"claude-sonnet-5-5"},
	}
	if enableFailover {
		cfg.Routing.Failover = config.FailoverConfig{
			Enabled:     true,
			MaxAttempts: 2,
		}
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
			"gpt-5.5": {{Provider: "openai", Weight: 100}},
		}
	}

	outGuard := &dynamicOutputPhraseGuardrail{}
	cfg.Guardrails = config.GuardrailsConfig{
		Enabled:        true,
		DefaultTimeout: time.Second,
		Rules: []config.GuardrailRuleConfig{{
			Name:      outGuard.Name(),
			Stage:     "post",
			Mode:      "sync",
			Action:    "block",
			Threshold: 0.5,
		}},
	}

	store := tenant.NewStore()
	orgPricing := &tenant.CostTrackingConfig{
		Enabled: true,
		CustomPricing: map[string]*tenant.CustomPricing{
			"gpt-5.5":           {InputPerMTok: 1000, OutputPerMTok: 2000},
			"claude-sonnet-5-5": {InputPerMTok: 1000, OutputPerMTok: 2000},
		},
	}
	store.Set("org-edge-a", &tenant.OrgConfig{
		Cache:        &tenant.CacheConfig{Enabled: true},
		CostTracking: orgPricing,
	})
	store.Set("org-edge-b", &tenant.OrgConfig{
		Cache:        &tenant.CacheConfig{Enabled: true},
		CostTracking: orgPricing,
	})
	store.Set("org-edge-off", &tenant.OrgConfig{})

	providersRegistry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	mdb := testModelDBPtr()
	cachePlugin := cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute)
	cachePlugin.SetEdgeHandler(cacheplugin.NewEdgeCacheHandler(config.CacheEdgeConfig{
		Enabled:    true,
		DefaultTTL: 300,
	}))
	grRegistry := map[string]guardrails.Guardrail{outGuard.Name(): outGuard}
	grEngine := guardrails.NewEngine(cfg.Guardrails, grRegistry)
	grPlugin := guardrails.NewPlugin(grEngine, grRegistry, nil, nil, store)
	costPlg := costplugin.New(true, mdb.Load, store, nil)
	engine := pipeline.NewEngine(authplugin.New(keys, true), cachePlugin, grPlugin, costPlg)
	srv := New(cfg, "", providersRegistry, engine, keys, grEngine, nil, nil, mdb, store, nil)
	t.Cleanup(srv.asyncWorker.Stop)
	srv.ready.Store(true)
	return srv, keys, up, outGuard
}

func edgeCacheTestServer(t *testing.T) (*Server, *auth.KeyStore, *dialectUpstream) {
	srv, keys, up, _ := edgeCacheTestServerWithOptions(t, false)
	return srv, keys, up
}

func assertHasEdgeVary(t *testing.T, h http.Header) {
	t.Helper()
	got := strings.ToLower(strings.Join(h.Values("Vary"), ","))
	for _, want := range []string{"authorization", "x-api-key", "x-goog-api-key"} {
		if !strings.Contains(got, want) {
			t.Fatalf("Vary = %v, missing %q", h.Values("Vary"), want)
		}
	}
}

func assertNoEdgeCacheHeaders(t *testing.T, h http.Header) {
	t.Helper()
	if got := h.Get("Cache-Control"); got != "" {
		t.Fatalf("expected empty Cache-Control on error response, got %q", got)
	}
	if got := h.Get("ETag"); got != "" {
		t.Fatalf("expected empty ETag on error response, got %q", got)
	}
	gotVary := strings.ToLower(strings.Join(h.Values("Vary"), ","))
	for _, tok := range []string{"authorization", "x-api-key", "x-goog-api-key"} {
		if strings.Contains(gotVary, tok) {
			t.Fatalf("expected no edge Vary credential token %q on error response, got %v", tok, h.Values("Vary"))
		}
	}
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
	rawKeyOrgA := cacheplugin.BuildCacheKey(cache.OrgScope("org-edge-a"), "default", &models.ChatCompletionRequest{
		Model: "gpt-5.5",
		Messages: []models.Message{{
			Role:    "user",
			Content: json.RawMessage(`"hello edge"`),
		}},
	})

	// 1. Authenticated Org A request receives edge cache headers, full Vary, and a derived ETag.
	w1 := send("/v1/chat/completions", "sk-agentcc-edge-a", chatBody, map[string]string{
		edge.WorkerVersionHeader: edge.WorkerVersion,
	})
	if w1.Code != http.StatusOK {
		t.Fatalf("org A prime: status = %d, want 200: %s", w1.Code, w1.Body.String())
	}
	etagA := w1.Header().Get("ETag")
	if etagA == "" {
		t.Fatal("expected non-empty ETag on cacheable response")
	}
	if etagA == `"`+rawKeyOrgA+`"` || strings.Contains(etagA, rawKeyOrgA) {
		t.Fatalf("ETag %q exposes raw internal cache key %q", etagA, rawKeyOrgA)
	}
	if got := w1.Header().Get("Cache-Control"); got != "public, max-age=300" {
		t.Fatalf("Cache-Control = %q, want %q", got, "public, max-age=300")
	}
	assertHasEdgeVary(t, w1.Header())
	if w1.Header().Get("x-agentcc-cost") == "" {
		t.Fatal("expected miss response to carry x-agentcc-cost")
	}
	if up.served() != 1 {
		t.Fatalf("upstream calls = %d, want 1", up.served())
	}

	// 2. Same Org A conditional request with current worker version returns 304 without calling upstream
	// and without emitting stale/bogus cost headers.
	w2 := send("/v1/chat/completions", "sk-agentcc-edge-a", chatBody, map[string]string{
		"If-None-Match":          etagA,
		edge.WorkerVersionHeader: edge.WorkerVersion,
	})
	if w2.Code != http.StatusNotModified {
		t.Fatalf("org A conditional: status = %d, want 304: %s", w2.Code, w2.Body.String())
	}
	if w2.Body.Len() != 0 {
		t.Fatalf("304 response must have empty body, got %q", w2.Body.String())
	}
	if got := w2.Header().Get("ETag"); got != etagA {
		t.Fatalf("304 ETag = %q, want %q", got, etagA)
	}
	assertHasEdgeVary(t, w2.Header())
	if got := w2.Header().Get("x-agentcc-cost"); got != "" {
		t.Fatalf("304 response must not carry x-agentcc-cost, got %q", got)
	}
	if up.served() != 1 {
		t.Fatalf("upstream calls after 304 = %d, want 1", up.served())
	}

	// 2b. Second key in the SAME org using the SAME Authorization header style also revalidates
	// against Org A's org-scoped ETag, proving that Org B's miss below reflects org isolation rather
	// than key-string mismatch.
	wA2 := send("/v1/chat/completions", "sk-agentcc-edge-a2", chatBody, map[string]string{
		"If-None-Match":          etagA,
		edge.WorkerVersionHeader: edge.WorkerVersion,
	})
	if wA2.Code != http.StatusNotModified {
		t.Fatalf("same-org second key conditional: status = %d, want 304: %s", wA2.Code, wA2.Body.String())
	}
	if up.served() != 1 {
		t.Fatalf("upstream calls after same-org second key 304 = %d, want 1", up.served())
	}

	// 2c. Pre-v2 edge workers (missing version header or old version) are NOT treated as
	// edge revalidations (answer full 200, never 304; legacy worker with x-agentcc-edge-region
	// gets Cache-Control: no-store and no ETag).
	wNoVer := send("/v1/chat/completions", "sk-agentcc-edge-a", chatBody, map[string]string{
		"If-None-Match": etagA,
	})
	if wNoVer.Code != http.StatusOK {
		t.Fatalf("request without worker version header: status = %d, want 200", wNoVer.Code)
	}
	wOldWorker := send("/v1/chat/completions", "sk-agentcc-edge-a", chatBody, map[string]string{
		"If-None-Match":         etagA,
		"x-agentcc-edge-region": "us-east",
	})
	if wOldWorker.Code != http.StatusOK {
		t.Fatalf("legacy v1 worker request: status = %d, want 200", wOldWorker.Code)
	}
	if got := wOldWorker.Header().Get("Cache-Control"); got != "no-store" {
		t.Fatalf("legacy v1 worker Cache-Control = %q, want no-store", got)
	}
	if got := wOldWorker.Header().Get("ETag"); got != "" {
		t.Fatalf("legacy v1 worker ETag = %q, want empty", got)
	}
	wOldVerHeader := send("/v1/chat/completions", "sk-agentcc-edge-a", chatBody, map[string]string{
		"If-None-Match":          etagA,
		"x-agentcc-edge-region":  "us-east",
		edge.WorkerVersionHeader: "1",
	})
	if wOldVerHeader.Code != http.StatusOK {
		t.Fatalf("old worker version=1 request: status = %d, want 200", wOldVerHeader.Code)
	}

	// 3. Force-refresh bypasses 304 and calls upstream.
	wRefresh := send("/v1/chat/completions", "sk-agentcc-edge-a", chatBody, map[string]string{
		"If-None-Match":                 etagA,
		edge.WorkerVersionHeader:        edge.WorkerVersion,
		"x-agentcc-cache-force-refresh": "true",
	})
	if wRefresh.Code != http.StatusOK || up.served() != 2 {
		t.Fatalf("force refresh: status=%d calls=%d, want 200 and 2 calls", wRefresh.Code, up.served())
	}

	// 4. Unauthenticated conditional request with Org A's ETag is rejected with 401.
	wUnauth := send("/v1/chat/completions", "", chatBody, map[string]string{
		"If-None-Match":          etagA,
		edge.WorkerVersionHeader: edge.WorkerVersion,
	})
	if wUnauth.Code != http.StatusUnauthorized {
		t.Fatalf("unauthenticated conditional: status = %d, want 401", wUnauth.Code)
	}

	// 5. Org B sending Org A's ETag misses conditional validation, receives a distinct ETag,
	// and even after Org B's own entry is primed still does not get 304 for Org A's ETag.
	wB := send("/v1/chat/completions", "sk-agentcc-edge-b", chatBody, map[string]string{
		"If-None-Match":          etagA,
		edge.WorkerVersionHeader: edge.WorkerVersion,
	})
	if wB.Code != http.StatusOK {
		t.Fatalf("org B with org A ETag: status = %d, want 200: %s", wB.Code, wB.Body.String())
	}
	etagB := wB.Header().Get("ETag")
	if etagB == "" || etagB == etagA {
		t.Fatalf("org B ETag = %q, want distinct non-empty ETag from org A (%q)", etagB, etagA)
	}
	wBWithA := send("/v1/chat/completions", "sk-agentcc-edge-b", chatBody, map[string]string{
		"If-None-Match":          etagA,
		edge.WorkerVersionHeader: edge.WorkerVersion,
	})
	if wBWithA.Code != http.StatusOK {
		t.Fatalf("primed org B with org A ETag: status = %d, want 200", wBWithA.Code)
	}
	wBWithOwn := send("/v1/chat/completions", "sk-agentcc-edge-b", chatBody, map[string]string{
		"If-None-Match":          etagB,
		edge.WorkerVersionHeader: edge.WorkerVersion,
	})
	if wBWithOwn.Code != http.StatusNotModified {
		t.Fatalf("primed org B with own ETag: status = %d, want 304", wBWithOwn.Code)
	}

	// 6. Org with caching disabled gets neither public Cache-Control nor ETag, and no 304.
	wOff := send("/v1/chat/completions", "sk-agentcc-edge-off", chatBody, map[string]string{
		"If-None-Match":          etagA,
		edge.WorkerVersionHeader: edge.WorkerVersion,
		"x-agentcc-metadata":     `{"edge_cache_control":"public, max-age=999","edge_cache_etag":"\"forged\"","edge_cache_worker_version":"2"}`,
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
	wRevoked := send("/v1/chat/completions", "sk-agentcc-edge-a", chatBody, map[string]string{
		"If-None-Match":          etagA,
		edge.WorkerVersionHeader: edge.WorkerVersion,
	})
	if wRevoked.Code != http.StatusUnauthorized {
		t.Fatalf("revoked key conditional: status = %d, want 401: %s", wRevoked.Code, wRevoked.Body.String())
	}
}

func TestEdgeConditionalRunsOutputGuardrailAndOmitsHeadersOnError(t *testing.T) {
	srv, _, up, outGuard := edgeCacheTestServerWithOptions(t, false)

	routes := []struct {
		name string
		path string
		body string
	}{
		{"chat", "/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"guardrail edge chat"}]}`},
		{"messages", "/v1/messages", `{"model":"gpt-5.5","max_tokens":16,"messages":[{"role":"user","content":"guardrail edge messages"}]}`},
		{"genai", "/v1beta/models/gpt-5.5:generateContent", `{"contents":[{"role":"user","parts":[{"text":"guardrail edge genai"}]}]}`},
	}

	etags := make(map[string]string, len(routes))
	for _, rt := range routes {
		req := httptest.NewRequest(http.MethodPost, rt.path, strings.NewReader(rt.body))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer sk-agentcc-edge-a")
		req.Header.Set("anthropic-version", "2023-06-01")
		req.Header.Set(edge.WorkerVersionHeader, edge.WorkerVersion)
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("%s prime: status = %d, want 200: %s", rt.name, w.Code, w.Body.String())
		}
		etag := w.Header().Get("ETag")
		if etag == "" {
			t.Fatalf("%s prime: missing ETag", rt.name)
		}
		etags[rt.name] = etag

		// Before tightening the output rule, conditional revalidation succeeds with 304.
		reval := httptest.NewRequest(http.MethodPost, rt.path, strings.NewReader(rt.body))
		reval.Header.Set("Content-Type", "application/json")
		reval.Header.Set("Authorization", "Bearer sk-agentcc-edge-a")
		reval.Header.Set("anthropic-version", "2023-06-01")
		reval.Header.Set("If-None-Match", etag)
		reval.Header.Set(edge.WorkerVersionHeader, edge.WorkerVersion)
		wReval := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(wReval, reval)
		if wReval.Code != http.StatusNotModified {
			t.Fatalf("%s pre-tighten conditional: status = %d, want 304", rt.name, wReval.Code)
		}
	}
	callsBeforeTighten := up.served()

	// Tighten the output guardrail after caching so the cached reply is now blocked.
	outGuard.SetPhrase("edge cached reply")

	for _, rt := range routes {
		// 1. Edge revalidation (If-None-Match + v2) must be turned away (403, not 304)
		// with no edge cache headers.
		reval := httptest.NewRequest(http.MethodPost, rt.path, strings.NewReader(rt.body))
		reval.Header.Set("Content-Type", "application/json")
		reval.Header.Set("Authorization", "Bearer sk-agentcc-edge-a")
		reval.Header.Set("anthropic-version", "2023-06-01")
		reval.Header.Set("If-None-Match", etags[rt.name])
		reval.Header.Set(edge.WorkerVersionHeader, edge.WorkerVersion)
		wReval := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(wReval, reval)
		if wReval.Code != http.StatusForbidden {
			t.Fatalf("%s tightened conditional: status = %d, want 403: %s", rt.name, wReval.Code, wReval.Body.String())
		}
		assertNoEdgeCacheHeaders(t, wReval.Header())

		// 2. Normal cache hit (no If-None-Match) after tightening must also omit edge cache headers.
		exact := httptest.NewRequest(http.MethodPost, rt.path, strings.NewReader(rt.body))
		exact.Header.Set("Content-Type", "application/json")
		exact.Header.Set("Authorization", "Bearer sk-agentcc-edge-a")
		exact.Header.Set("anthropic-version", "2023-06-01")
		exact.Header.Set(edge.WorkerVersionHeader, edge.WorkerVersion)
		wExact := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(wExact, exact)
		if wExact.Code != http.StatusForbidden {
			t.Fatalf("%s tightened exact hit: status = %d, want 403: %s", rt.name, wExact.Code, wExact.Body.String())
		}
		assertNoEdgeCacheHeaders(t, wExact.Header())
	}

	if up.served() != callsBeforeTighten {
		t.Fatalf("tightened guardrail checks unexpectedly called upstream: got %d, want %d", up.served(), callsBeforeTighten)
	}
}

func TestEdgeAsyncRequestWithIfNoneMatchReturnsFullResponse(t *testing.T) {
	srv, _, _ := edgeCacheTestServer(t)

	const chatBody = `{"model":"gpt-5.5","messages":[{"role":"user","content":"async if-none-match"}]}`

	// Prime the synchronous cache and capture the ETag.
	primeReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(chatBody))
	primeReq.Header.Set("Content-Type", "application/json")
	primeReq.Header.Set("Authorization", "Bearer sk-agentcc-edge-a")
	primeReq.Header.Set(edge.WorkerVersionHeader, edge.WorkerVersion)
	wPrime := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(wPrime, primeReq)
	if wPrime.Code != http.StatusOK {
		t.Fatalf("prime status = %d, want 200: %s", wPrime.Code, wPrime.Body.String())
	}
	etag := wPrime.Header().Get("ETag")
	if etag == "" {
		t.Fatal("expected ETag on primed response")
	}

	// Submit an async request carrying both If-None-Match and the v2 worker version header.
	asyncReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(chatBody))
	asyncReq.Header.Set("Content-Type", "application/json")
	asyncReq.Header.Set("Authorization", "Bearer sk-agentcc-edge-a")
	asyncReq.Header.Set("x-agentcc-async", "true")
	asyncReq.Header.Set("If-None-Match", etag)
	asyncReq.Header.Set(edge.WorkerVersionHeader, edge.WorkerVersion)
	wAsync := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(wAsync, asyncReq)
	if wAsync.Code != http.StatusAccepted {
		t.Fatalf("async submit status = %d, want 202: %s", wAsync.Code, wAsync.Body.String())
	}
	var submitted struct {
		JobID string `json:"job_id"`
	}
	if err := json.Unmarshal(wAsync.Body.Bytes(), &submitted); err != nil || submitted.JobID == "" {
		t.Fatalf("async submit body = %s (err=%v)", wAsync.Body.String(), err)
	}

	// Poll until the background async worker completes the job.
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		pollReq := httptest.NewRequest(http.MethodGet, "/v1/async/"+submitted.JobID, nil)
		pollReq.Header.Set("Authorization", "Bearer sk-agentcc-edge-a")
		wPoll := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(wPoll, pollReq)
		if wPoll.Code != http.StatusOK {
			t.Fatalf("async poll status = %d, want 200: %s", wPoll.Code, wPoll.Body.String())
		}
		var result struct {
			Status   string                         `json:"status"`
			Response *models.ChatCompletionResponse `json:"response"`
		}
		if err := json.Unmarshal(wPoll.Body.Bytes(), &result); err != nil {
			t.Fatalf("decode async poll response: %v (%s)", err, wPoll.Body.String())
		}
		if result.Status == "completed" {
			if result.Response == nil || len(result.Response.Choices) == 0 {
				t.Fatalf("async job completed with empty/null response: %s", wPoll.Body.String())
			}
			if !strings.Contains(string(result.Response.Choices[0].Message.Content), "edge cached reply") {
				t.Fatalf("async job response content = %s, want edge cached reply", string(result.Response.Choices[0].Message.Content))
			}
			return
		}
		if result.Status == "failed" {
			t.Fatalf("async job failed unexpectedly: %s", wPoll.Body.String())
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for async job %s to complete", submitted.JobID)
}

func TestEdgeCacheConditional304AcrossCachedRoutes(t *testing.T) {
	runRouteCase := func(t *testing.T, srv *Server, up *dialectUpstream, name, path, body string) {
		t.Helper()
		before := up.served()
		req1 := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
		req1.Header.Set("Content-Type", "application/json")
		req1.Header.Set("Authorization", "Bearer sk-agentcc-edge-a")
		req1.Header.Set("anthropic-version", "2023-06-01")
		req1.Header.Set(edge.WorkerVersionHeader, edge.WorkerVersion)
		w1 := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w1, req1)
		if w1.Code != http.StatusOK {
			t.Fatalf("%s prime: status = %d, want 200: %s", name, w1.Code, w1.Body.String())
		}
		etag := w1.Header().Get("ETag")
		if etag == "" {
			t.Fatalf("%s prime: expected non-empty ETag", name)
		}
		assertHasEdgeVary(t, w1.Header())
		afterPrime := up.served()
		if afterPrime != before+1 {
			t.Fatalf("%s prime: upstream calls = %d, want %d", name, afterPrime, before+1)
		}

		// With v2 worker version marker -> 304 Not Modified without calling upstream.
		req2 := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
		req2.Header.Set("Content-Type", "application/json")
		req2.Header.Set("Authorization", "Bearer sk-agentcc-edge-a")
		req2.Header.Set("anthropic-version", "2023-06-01")
		req2.Header.Set("If-None-Match", etag)
		req2.Header.Set(edge.WorkerVersionHeader, edge.WorkerVersion)
		w2 := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w2, req2)
		if w2.Code != http.StatusNotModified {
			t.Fatalf("%s conditional: status = %d, want 304: %s", name, w2.Code, w2.Body.String())
		}
		if w2.Body.Len() != 0 {
			t.Fatalf("%s conditional 304 must have empty body", name)
		}
		assertHasEdgeVary(t, w2.Header())
		if up.served() != afterPrime {
			t.Fatalf("%s conditional called upstream: afterPrime=%d now=%d", name, afterPrime, up.served())
		}

		// Without worker version marker -> served as 200 (not 304).
		reqOld := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
		reqOld.Header.Set("Content-Type", "application/json")
		reqOld.Header.Set("Authorization", "Bearer sk-agentcc-edge-a")
		reqOld.Header.Set("anthropic-version", "2023-06-01")
		reqOld.Header.Set("If-None-Match", etag)
		wOld := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(wOld, reqOld)
		if wOld.Code != http.StatusOK {
			t.Fatalf("%s without worker version: status = %d, want 200: %s", name, wOld.Code, wOld.Body.String())
		}
	}

	srv, _, up := edgeCacheTestServer(t)
	routes := []struct {
		name string
		path string
		body string
	}{
		{"chat_completions", "/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"hello chat route"}]}`},
		{"completions_native", "/v1/completions", `{"model":"gpt-5.5","prompt":"hello completions"}`},
		{"completions_translated", "/v1/completions", `{"model":"claude-sonnet-5-5","prompt":"hello translated completions"}`},
		{"messages_translated", "/v1/messages", `{"model":"gpt-5.5","max_tokens":16,"messages":[{"role":"user","content":"hello messages"}]}`},
		{"genai_translated", "/v1beta/models/gpt-5.5:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hello genai"}]}]}`},
		{"genai_provider_translated", "/v1beta/models/openai/gpt-5.5:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hello genai provider"}]}]}`},
	}

	for _, rt := range routes {
		t.Run(rt.name, func(t *testing.T) {
			runRouteCase(t, srv, up, rt.name, rt.path, rt.body)
		})
	}

	// A native completion that sets echo bypasses the response cache (its key
	// does not cover echo), so it is never edge cacheable: every request
	// reaches upstream and gets no ETag or 304.
	t.Run("completions_native_echo_not_cached", func(t *testing.T) {
		body := `{"model":"gpt-5.5","prompt":"hello completions echo","echo":true}`
		before := up.served()
		for i := 0; i < 2; i++ {
			req := httptest.NewRequest(http.MethodPost, "/v1/completions", strings.NewReader(body))
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("Authorization", "Bearer sk-agentcc-edge-a")
			req.Header.Set(edge.WorkerVersionHeader, edge.WorkerVersion)
			req.Header.Set("If-None-Match", `"anything"`)
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			if w.Code != http.StatusOK {
				t.Fatalf("native completion %d: status = %d, want 200: %s", i, w.Code, w.Body.String())
			}
			if etag := w.Header().Get("ETag"); etag != "" {
				t.Fatalf("native completion %d: ETag %q, want none", i, etag)
			}
			if cc := w.Header().Get("Cache-Control"); strings.Contains(cc, "public") {
				t.Fatalf("native completion %d: Cache-Control %q must not be public", i, cc)
			}
			if !strings.Contains(w.Body.String(), "text_completion") {
				t.Fatalf("native completion %d: body is not the native shape: %s", i, w.Body.String())
			}
		}
		if got := up.served() - before; got != 2 {
			t.Fatalf("native completion upstream calls = %d, want 2", got)
		}
	})

	t.Run("chat_completions_failover", func(t *testing.T) {
		foSrv, _, foUp, _ := edgeCacheTestServerWithOptions(t, true)
		runRouteCase(t, foSrv, foUp, "chat_completions_failover", "/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"hello failover route"}]}`)
	})
}

// A caller's own edge_region, edge_worker_version and async_request land
// beside the server's markers, which the caller can neither set nor blank,
// whichever is read first: /v1/messages reads the cache headers before the
// caller's metadata, the other routes after it.
func TestCallerEdgeDimensionsLandBesideTheServersMarkers(t *testing.T) {
	const metadata = `{"edge_region":"eu","edge_worker_version":"7","async_request":"no",` +
		`"edge_cache_region":"","edge_cache_worker_version":"2","edge_cache_async":"false"}`
	own := map[string]string{"edge_region": "eu", "edge_worker_version": "7", "async_request": "no"}

	for _, tc := range []struct {
		name  string
		apply func(rc *models.RequestContext, r *http.Request)
	}{
		{"caller metadata first", func(rc *models.RequestContext, r *http.Request) {
			applyCallerMetadata(rc, r, nil)
			applyCacheHeaders(rc, r)
		}},
		{"cache headers first", func(rc *models.RequestContext, r *http.Request) {
			applyCacheHeaders(rc, r)
			applyCallerMetadata(rc, r, nil)
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := httptest.NewRequest(http.MethodPost, "/v1/messages", nil)
			r.Header.Set("x-agentcc-metadata", metadata)
			r.Header.Set("x-agentcc-edge-region", "us-east")
			r.Header.Set(edge.WorkerVersionHeader, "1")
			r.Header.Set("x-agentcc-async", "true")
			rc := &models.RequestContext{Metadata: map[string]string{}}
			tc.apply(rc, r)

			want := map[string]string{
				"edge_cache_region":         "us-east",
				"edge_cache_worker_version": "1",
				"edge_cache_async":          "true",
			}
			maps.Copy(want, own)
			if !maps.Equal(rc.Metadata, want) {
				t.Errorf("Metadata = %v, want %v", rc.Metadata, want)
			}

			// An async job drops the worker's markers, not the caller's
			// dimensions.
			stripEdgeRevalidation(rc.Metadata)
			want = map[string]string{"edge_cache_async": "true"}
			maps.Copy(want, own)
			if !maps.Equal(rc.Metadata, want) {
				t.Errorf("async job Metadata = %v, want %v", rc.Metadata, want)
			}
		})
	}
}

// A caller's dimensions never decide edge caching: tagged traffic is cached
// and revalidated as untagged traffic is, and an old worker stays an old
// worker whatever the caller's metadata says.
func TestCallerEdgeDimensionsDoNotChangeEdgeCaching(t *testing.T) {
	srv, _, _ := edgeCacheTestServer(t)
	for _, rt := range []struct {
		name string
		path string
		body string
	}{
		{"chat", "/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"tagged edge chat"}]}`},
		{"messages", "/v1/messages", `{"model":"gpt-5.5","max_tokens":16,"messages":[{"role":"user","content":"tagged edge messages"}]}`},
	} {
		t.Run(rt.name, func(t *testing.T) {
			send := func(headers map[string]string) *httptest.ResponseRecorder {
				req := httptest.NewRequest(http.MethodPost, rt.path, strings.NewReader(rt.body))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer sk-agentcc-edge-a")
				req.Header.Set("anthropic-version", "2023-06-01")
				for k, v := range headers {
					req.Header.Set(k, v)
				}
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)
				return w
			}
			const tags = `{"edge_region":"eu","edge_worker_version":"7","async_request":"true"}`

			prime := send(map[string]string{
				edge.WorkerVersionHeader: edge.WorkerVersion,
				"x-agentcc-metadata":     tags,
			})
			etag := prime.Header().Get("ETag")
			if prime.Code != http.StatusOK || etag == "" {
				t.Fatalf("tagged prime: status = %d, ETag = %q, want 200 with an ETag: %s", prime.Code, etag, prime.Body.String())
			}
			again := send(map[string]string{
				"If-None-Match":          etag,
				edge.WorkerVersionHeader: edge.WorkerVersion,
				"x-agentcc-metadata":     tags,
			})
			if again.Code != http.StatusNotModified {
				t.Fatalf("tagged revalidation: status = %d, want 304: %s", again.Code, again.Body.String())
			}

			old := send(map[string]string{
				"If-None-Match":         etag,
				"x-agentcc-edge-region": "us-east",
				"x-agentcc-metadata":    `{"edge_region":"","edge_cache_region":"","edge_cache_worker_version":"2"}`,
			})
			if old.Code != http.StatusOK {
				t.Fatalf("old worker: status = %d, want 200: %s", old.Code, old.Body.String())
			}
			if got := old.Header().Get("ETag"); got != "" {
				t.Fatalf("old worker ETag = %q, want empty", got)
			}
			if got := old.Header().Get("Cache-Control"); strings.Contains(got, "public") {
				t.Fatalf("old worker Cache-Control = %q, must not be public", got)
			}
		})
	}
}

func TestIsBlockedMetadataKeyEdgeCacheFamily(t *testing.T) {
	blocked := []string{
		"edge_cache", "edge_cache_control", "edge_cache_vary", "edge_cache_etag",
		"edge_cache_region", "edge_cache_worker_version", "if_none_match", "edge_cache_async",
		"EDGE_CACHE_CONTROL", "Edge_Cache_Worker_Version", "If_None_Match", "Edge_Cache_Async",
	}
	for _, k := range blocked {
		if !isBlockedMetadataKey(k) {
			t.Errorf("%q is writable by callers but the server owns it", k)
		}
	}
	if !isBlockedMetadataKey("edge_cache_opt_in") {
		t.Error("edge_cache_opt_in is server-managed and must not be writable by callers")
	}
}
