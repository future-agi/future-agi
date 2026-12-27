package server

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func startNamedMockOpenAI(t *testing.T, tag string, hits *atomic.Int32, statusFn func(int32) int, blockCh <-chan struct{}) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		isResponses := strings.HasSuffix(r.URL.Path, "/responses")
		if !strings.HasSuffix(r.URL.Path, "/chat/completions") && !isResponses {
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"object":"list","data":[]}`)
			return
		}
		n := hits.Add(1)
		if blockCh != nil {
			select {
			case <-blockCh:
			case <-r.Context().Done():
				return
			}
		}
		if statusFn != nil {
			if st := statusFn(n); st >= 400 {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(st)
				_, _ = fmt.Fprintf(w, `{"error":{"message":"upstream %s error","type":"server_error"}}`, tag)
				return
			}
		}
		w.Header().Set("Content-Type", "application/json")
		if isResponses {
			_, _ = fmt.Fprintf(w, `{"id":"resp-%s-%d","object":"response","model":"gpt-4o","status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"from-%s"}]}],"usage":{"input_tokens":10,"output_tokens":10,"total_tokens":20}}`, tag, n, tag)
			return
		}
		_, _ = fmt.Fprintf(w, `{"id":"%s-%d","object":"chat.completion","created":1,"model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"from-%s"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":10,"total_tokens":20}}`, tag, n, tag)
	}))
	t.Cleanup(srv.Close)
	return srv
}

func TestProviderRateLimit_OperatorFailoverSkipsSaturatedProviderAndReturns429WhenAllExhausted(t *testing.T) {
	var primaryHits, backupHits atomic.Int32
	primaryUp := startNamedMockOpenAI(t, "primary", &primaryHits, nil, nil)
	backupUp := startNamedMockOpenAI(t, "backup", &backupHits, nil, nil)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.RateLimiting.Enabled = true
	// Without prices this is the order of the priorities, so every request tries
	// primary first. By weight, one in fifty runs had no fallback to count.
	cfg.Routing.DefaultStrategy = "cost-optimized"
	cfg.Routing.Failover.Enabled = true
	cfg.Routing.Failover.MaxAttempts = 2
	cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
		"gpt-4o": {
			{Provider: "primary", Priority: 1},
			{Provider: "backup", Priority: 2},
		},
	}
	cfg.Providers["primary"] = config.ProviderConfig{
		BaseURL:   primaryUp.URL + "/v1",
		APIKey:    "k-primary",
		APIFormat: "openai",
		Models:    []string{"gpt-4o"},
		RateLimit: &config.ProviderRateLimitConfig{RPM: 1},
	}
	cfg.Providers["backup"] = config.ProviderConfig{
		BaseURL:   backupUp.URL + "/v1",
		APIKey:    "k-backup",
		APIFormat: "openai",
		Models:    []string{"gpt-4o"},
		RateLimit: &config.ProviderRateLimitConfig{RPM: 1},
	}
	rawKey := "sk-agentcc-op-prov-rl-0123456789abcdef"
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "internal", Key: rawKey, Owner: "svc", KeyType: "internal",
	}}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	limiter := ratelimit.NewRateLimiter()
	t.Cleanup(limiter.Stop)
	rlPlugin := ratelimit.New(cfg.RateLimiting, keyStore, limiter)
	t.Cleanup(rlPlugin.Stop)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), rlPlugin)
	reg := metrics.NewRegistry()
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, reg, testModelDBPtr(), tenant.NewStore(), nil)
	srv.ready.Store(true)
	t.Cleanup(func() { srv.Shutdown(context.Background()) })

	send := func() *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
			bytes.NewBufferString(`{"model":"gpt-4o","max_tokens":32,"messages":[{"role":"user","content":"ping"}]}`))
		req.Header.Set("Authorization", "Bearer "+rawKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// Request 1 succeeds on primary; Request 2 fails over to backup because
	// primary is at RPM=1; Request 3 gets HTTP 429 (not 503!)
	// because every candidate provider is at capacity.
	w1 := send()
	if w1.Code != http.StatusOK || primaryHits.Load() != 1 {
		t.Fatalf("req #1: %d %s, want 200 from primary", w1.Code, w1.Body.String())
	}
	w2 := send()
	if w2.Code != http.StatusOK {
		t.Fatalf("req #2 (failover to remaining provider): %d %s, want 200", w2.Code, w2.Body.String())
	}
	if primaryHits.Load() != 1 || backupHits.Load() != 1 {
		t.Fatalf("upstream hits = primary:%d backup:%d, want 1 and 1", primaryHits.Load(), backupHits.Load())
	}
	if strings.Contains(reg.Render(), "agentcc_ratelimit_rejections_total") {
		t.Errorf("successful failover must not increment agentcc_ratelimit_rejections_total:\n%s", reg.Render())
	}

	w3 := send()
	if w3.Code != http.StatusTooManyRequests {
		t.Fatalf("req #3 (all providers saturated): %d %s, want 429 (not 503)", w3.Code, w3.Body.String())
	}
	scope := w3.Header().Get("x-agentcc-ratelimit-scope")
	if scope != "provider:primary" && scope != "provider:backup" {
		t.Errorf("req #3 x-agentcc-ratelimit-scope = %q, want provider:primary or provider:backup", scope)
	}
	if w3.Header().Get("Retry-After") == "" {
		t.Errorf("req #3 missing Retry-After header")
	}

	rendered := reg.Render()
	if !strings.Contains(rendered, `agentcc_ratelimit_provider_fallback_total{dimension="rpm",provider="primary"} 1`) {
		t.Errorf("prometheus metrics missing single actual provider fallback:\n%s", rendered)
	}
	if strings.Contains(rendered, `agentcc_ratelimit_provider_fallback_total{dimension="rpm",provider="backup"}`) {
		t.Errorf("total-exhaustion 429 must not increment provider_fallback_total:\n%s", rendered)
	}
	if !strings.Contains(rendered, `agentcc_ratelimit_rejections_total{dimension="rpm",scope="provider"} 1`) {
		t.Errorf("prometheus metrics missing single provider rejection after exhaustion:\n%s", rendered)
	}
}

func TestProviderRateLimit_CustomerOrgBYOKFailoverAndRollbackOnUpstreamError(t *testing.T) {
	var p1Hits, p2Hits atomic.Int32
	// p1 fails its 1st call with 502 so we prove ProviderHold.Rollback() frees
	// p1's TPM + concurrency before failover tries p2; p1 succeeds on call 2.
	p1Up := startNamedMockOpenAI(t, "org-p1", &p1Hits, func(n int32) int {
		if n == 1 {
			return http.StatusBadGateway
		}
		return http.StatusOK
	}, nil)
	p2Up := startNamedMockOpenAI(t, "org-p2", &p2Hits, nil, nil)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.RateLimiting.Enabled = true
	rawKey := "sk-agentcc-byok-prov-rl-0123456789abcdef"
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "customer-key", Key: rawKey, Owner: "cust", KeyType: "customer",
		Metadata: map[string]string{"org_id": "org-byok"},
	}}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	tenants := tenant.NewStore()
	tenants.Set("org-byok", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"p1": {Enabled: true, APIKey: "k1", APIFormat: "openai", Models: []string{"gpt-4o"}},
			"p2": {Enabled: true, APIKey: "k2", APIFormat: "openai", Models: []string{"gpt-4o"}},
		},
		Routing: &tenant.RoutingConfig{
			Failover: &tenant.FailoverConfig{Enabled: true, MaxAttempts: 2},
		},
		RateLimiting: &tenant.RateLimitConfig{
			Enabled:             true,
			DefaultOutputTokens: 1, // each call has to fit under p1's tokens first
			Providers: map[string]*tenant.RateLimitBucket{
				"p1": {TPM: 100, MaxConcurrent: 1},
				"p2": {RPM: 1},
			},
		},
	})

	limiter := ratelimit.NewRateLimiter()
	t.Cleanup(limiter.Stop)
	rlPlugin := ratelimit.New(cfg.RateLimiting, keyStore, limiter)
	t.Cleanup(rlPlugin.Stop)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), rlPlugin)
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), tenants, nil)
	srv.handlers.orgProviderCache = providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"p1": {BaseURL: p1Up.URL + "/v1", APIFormat: "openai"},
		"p2": {BaseURL: p2Up.URL + "/v1", APIFormat: "openai"},
	}, false)
	t.Cleanup(srv.handlers.orgProviderCache.EvictAll)
	srv.ready.Store(true)
	t.Cleanup(func() { srv.Shutdown(context.Background()) })

	send := func(maxTok int) *httptest.ResponseRecorder {
		body := fmt.Sprintf(`{"model":"gpt-4o","max_tokens":%d,"messages":[{"role":"user","content":"hi"}]}`, maxTok)
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+rawKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// Req 1: tries p1 (TPM estimate ~64 <= 100), p1 returns 502 -> p1 hold
	// rolls back (refunds TPM + releases concurrency lease!) -> failover tries
	// p2 -> succeeds (200), spending p2's RPM=1!
	w1 := send(60)
	if w1.Code != http.StatusOK || !strings.Contains(w1.Body.String(), "from-org-p2") {
		t.Fatalf("req #1: %d %s, want 200 from-org-p2", w1.Code, w1.Body.String())
	}

	// Req 2: p1's TPM was refunded on rollback (still 0/100!) so p1 admits
	// estimate ~64 <= 100 and succeeds (200), settling to 20 actual tokens.
	w2 := send(60)
	if w2.Code != http.StatusOK || !strings.Contains(w2.Body.String(), "from-org-p1") {
		t.Fatalf("req #2 (p1 after rollback): %d %s, want 200 from-org-p1", w2.Code, w2.Body.String())
	}

	// Req 3: estimate ~94 exceeds p1's remaining 80 TPM -> p1 excluded ->
	// tries p2 -> p2's RPM=1 is spent -> ALL candidates exhausted -> 429!
	w3 := send(90)
	if w3.Code != http.StatusTooManyRequests {
		t.Fatalf("req #3 (all BYOK providers saturated): %d %s, want 429", w3.Code, w3.Body.String())
	}
	if scope := w3.Header().Get("x-agentcc-ratelimit-scope"); scope != "provider:p2" && scope != "provider:p1" {
		t.Errorf("req #3 scope = %q, want provider:p1 or provider:p2", scope)
	}
}

func TestProviderRateLimit_DirectCallEnforcesOrgProviderLimit(t *testing.T) {
	var hits atomic.Int32
	up := startNamedMockOpenAI(t, "only", &hits, nil, nil)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.RateLimiting.Enabled = true
	cfg.Providers["only"] = config.ProviderConfig{
		BaseURL: up.URL + "/v1", APIKey: "k", APIFormat: "openai", Models: []string{"gpt-4o"},
	}
	rawKey := "sk-agentcc-direct-prov-rl-0123456789abcdef"
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "direct", Key: rawKey, Owner: "svc", KeyType: "internal",
		Metadata: map[string]string{"org_id": "org-direct"},
	}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	tenants := tenant.NewStore()
	tenants.Set("org-direct", &tenant.OrgConfig{
		RateLimiting: &tenant.RateLimitConfig{
			Enabled:   true,
			Providers: map[string]*tenant.RateLimitBucket{"only": {RPM: 1}},
		},
	})
	limiter := ratelimit.NewRateLimiter()
	t.Cleanup(limiter.Stop)
	rlPlugin := ratelimit.New(cfg.RateLimiting, keyStore, limiter)
	t.Cleanup(rlPlugin.Stop)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), rlPlugin)
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), tenants, nil)
	srv.ready.Store(true)
	t.Cleanup(func() { srv.Shutdown(context.Background()) })

	send := func() *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
			bytes.NewBufferString(`{"model":"gpt-4o","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`))
		req.Header.Set("Authorization", "Bearer "+rawKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	if w := send(); w.Code != http.StatusOK {
		t.Fatalf("direct #1: %d %s, want 200", w.Code, w.Body.String())
	}
	w2 := send()
	if w2.Code != http.StatusTooManyRequests {
		t.Fatalf("direct #2: %d %s, want 429", w2.Code, w2.Body.String())
	}
	if got := w2.Header().Get("x-agentcc-ratelimit-scope"); got != "provider:only" {
		t.Errorf("direct #2 scope header = %q, want provider:only", got)
	}
}

func TestProviderRateLimit_RedisSharedAcrossTwoGatewayReplicas(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("set TEST_REDIS_ADDR to run multi-replica Redis provider failover test")
	}
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	prefix := fmt.Sprintf("test:PR2ProvFailover:%d:", time.Now().UnixNano())

	var p1Hits, p2Hits atomic.Int32
	p1Up := startNamedMockOpenAI(t, "p1", &p1Hits, nil, nil)
	p2Up := startNamedMockOpenAI(t, "p2", &p2Hits, nil, nil)
	rawKey := "sk-agentcc-redis-prov-0123456789abcdef"

	newReplica := func() (*Server, *redisstate.Client) {
		c, err := redisstate.NewClient(redisstate.Config{Address: addr, DB: db, Timeout: 2 * time.Second})
		if err != nil {
			t.Fatalf("redis connect: %v", err)
		}
		t.Cleanup(func() { _ = c.Close() })
		cfg := config.DefaultConfig()
		cfg.Auth.Enabled = true
		cfg.RateLimiting.Enabled = true
		cfg.Routing.DefaultStrategy = "weighted"
		cfg.Routing.Failover.Enabled = true
		cfg.Routing.Failover.MaxAttempts = 2
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
			"gpt-4o": {{Provider: "p1", Weight: 100}, {Provider: "p2", Weight: 1}},
		}
		cfg.Providers["p1"] = config.ProviderConfig{
			BaseURL: p1Up.URL + "/v1", APIKey: "k1", APIFormat: "openai", Models: []string{"gpt-4o"},
			RateLimit: &config.ProviderRateLimitConfig{RPM: 1},
		}
		cfg.Providers["p2"] = config.ProviderConfig{
			BaseURL: p2Up.URL + "/v1", APIKey: "k2", APIFormat: "openai", Models: []string{"gpt-4o"},
			RateLimit: &config.ProviderRateLimitConfig{RPM: 1},
		}
		cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "internal", Key: rawKey, Owner: "svc", KeyType: "internal"}}
		registry, err := providers.NewRegistry(cfg)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { registry.Close() })
		keyStore := auth.NewKeyStore(cfg.Auth)
		local := ratelimit.NewRateLimiter()
		t.Cleanup(local.Stop)
		rlPlugin := ratelimit.New(cfg.RateLimiting, keyStore, redisstate.NewRateLimiter(c, local, prefix))
		t.Cleanup(rlPlugin.Stop)
		engine := pipeline.NewEngine(authplugin.New(keyStore, true), rlPlugin)
		srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil, c)
		srv.ready.Store(true)
		t.Cleanup(func() { srv.Shutdown(context.Background()) })
		return srv, c
	}

	srvA, c := newReplica()
	srvB, _ := newReplica()
	t.Cleanup(func() {
		ctx := context.Background()
		iter := c.Redis().Scan(ctx, 0, prefix+"*", 200).Iterator()
		for iter.Next(ctx) {
			c.Redis().Del(ctx, iter.Val())
		}
	})

	send := func(s *Server) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
			bytes.NewBufferString(`{"model":"gpt-4o","max_tokens":16,"messages":[{"role":"user","content":"ping"}]}`))
		req.Header.Set("Authorization", "Bearer "+rawKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		s.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	if w := send(srvA); w.Code != http.StatusOK {
		t.Fatalf("replica A #1: %d %s", w.Code, w.Body.String())
	}
	if w := send(srvB); w.Code != http.StatusOK {
		t.Fatalf("replica B #2 (shared Redis failover): %d %s", w.Code, w.Body.String())
	}
	if p1Hits.Load() != 1 || p2Hits.Load() != 1 {
		t.Fatalf("shared Redis hits = p1:%d p2:%d, want 1 and 1", p1Hits.Load(), p2Hits.Load())
	}
	if w := send(srvA); w.Code != http.StatusTooManyRequests {
		t.Fatalf("replica A #3 (all providers saturated across replicas): %d %s, want 429", w.Code, w.Body.String())
	}
}

// Regression test for Item 3: /v1/responses with provider failover must admit
// provider rate limits ONCE against the failover-selected provider (not twice,
// and never against stale rc.Provider inside beforeNativeDispatch).
func TestProviderRateLimit_ResponsesFailoverAdmitsOnceAgainstSelectedProvider(t *testing.T) {
	var primaryHits, backupHits atomic.Int32
	primaryUp := startNamedMockOpenAI(t, "resp-primary", &primaryHits, nil, nil)
	backupUp := startNamedMockOpenAI(t, "resp-backup", &backupHits, nil, nil)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.RateLimiting.Enabled = true
	cfg.Routing.DefaultStrategy = "weighted"
	cfg.Routing.Failover.Enabled = true
	cfg.Routing.Failover.MaxAttempts = 2
	cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
		"gpt-4o": {
			{Provider: "primary", Weight: 100},
			{Provider: "backup", Weight: 1},
		},
	}
	cfg.Providers["primary"] = config.ProviderConfig{
		BaseURL: primaryUp.URL + "/v1", APIKey: "k1", APIFormat: "openai", Models: []string{"gpt-4o"},
		RateLimit: &config.ProviderRateLimitConfig{RPM: 1},
	}
	cfg.Providers["backup"] = config.ProviderConfig{
		BaseURL: backupUp.URL + "/v1", APIKey: "k2", APIFormat: "openai", Models: []string{"gpt-4o"},
		RateLimit: &config.ProviderRateLimitConfig{RPM: 1},
	}
	rawKey := "sk-agentcc-resp-fo-rl-0123456789abcdef"
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "internal", Key: rawKey, Owner: "svc", KeyType: "internal"}}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	limiter := ratelimit.NewRateLimiter()
	t.Cleanup(limiter.Stop)
	rlPlugin := ratelimit.New(cfg.RateLimiting, keyStore, limiter)
	t.Cleanup(rlPlugin.Stop)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), rlPlugin)
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil)
	srv.ready.Store(true)
	t.Cleanup(func() { srv.Shutdown(context.Background()) })

	send := func() *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/responses",
			bytes.NewBufferString(`{"model":"gpt-4o","input":"ping"}`))
		req.Header.Set("Authorization", "Bearer "+rawKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// Req 1 would fail 429 if beforeNativeDispatch double-admitted RPM=1.
	if w1 := send(); w1.Code != http.StatusOK {
		t.Fatalf("/v1/responses req #1: %d %s, want 200 (double-admitted?)", w1.Code, w1.Body.String())
	}
	// Req 2 fails over to backup; would fail 429 if beforeNativeDispatch checked stale rc.Provider.
	if w2 := send(); w2.Code != http.StatusOK {
		t.Fatalf("/v1/responses req #2 (failover): %d %s, want 200 (stale rc.Provider?)", w2.Code, w2.Body.String())
	}
	if primaryHits.Load() != 1 || backupHits.Load() != 1 {
		t.Fatalf("hits = primary:%d backup:%d, want 1 and 1", primaryHits.Load(), backupHits.Load())
	}
	if w3 := send(); w3.Code != http.StatusTooManyRequests {
		t.Fatalf("/v1/responses req #3 (all saturated): %d %s, want 429", w3.Code, w3.Body.String())
	}
}

// Regression test for Item 4: same-target retries inside executeProviderFailover
// must keep the target's provider concurrency hold alive across attempts.
func TestProviderRateLimit_FailoverRetriesPreserveConcurrencyHoldAcrossAttempts(t *testing.T) {
	var hits atomic.Int32
	retryEntered := make(chan struct{})
	releaseRetry := make(chan struct{})

	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/chat/completions") {
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"object":"list","data":[]}`)
			return
		}
		n := hits.Add(1)
		if n == 1 {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadGateway)
			_, _ = io.WriteString(w, `{"error":{"message":"transient","type":"server_error"}}`)
			return
		}
		if n == 2 {
			close(retryEntered)
			<-releaseRetry
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"ok","object":"chat.completion","created":1,"model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":5,"total_tokens":10}}`)
	}))
	t.Cleanup(up.Close)

	var backupHits atomic.Int32
	backupUp := startNamedMockOpenAI(t, "unused-backup", &backupHits, nil, nil)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.RateLimiting.Enabled = true
	cfg.Routing.DefaultStrategy = "cost-optimized"
	cfg.Routing.Failover.Enabled = true
	cfg.Routing.Failover.MaxAttempts = 1
	cfg.Routing.Retry.Enabled = true
	cfg.Routing.Retry.MaxRetries = 1
	cfg.Routing.Retry.InitialDelay = time.Millisecond
	cfg.Routing.Retry.MaxDelay = 5 * time.Millisecond
	cfg.Routing.Retry.OnStatusCodes = []int{500, 502, 503, 504}
	cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
		"gpt-4o": {
			{Provider: "primary", Priority: 1, Weight: 100},
			{Provider: "backup", Priority: 2, Weight: 1},
		},
	}
	cfg.Providers["primary"] = config.ProviderConfig{
		BaseURL: up.URL + "/v1", APIKey: "k1", APIFormat: "openai", Models: []string{"gpt-4o"},
		RateLimit: &config.ProviderRateLimitConfig{MaxConcurrent: 1},
	}
	cfg.Providers["backup"] = config.ProviderConfig{
		BaseURL: backupUp.URL + "/v1", APIKey: "k2", APIFormat: "openai", Models: []string{"gpt-4o"},
	}
	rawKey := "sk-agentcc-retry-hold-0123456789abcdef"
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "internal", Key: rawKey, Owner: "svc", KeyType: "internal"}}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	limiter := ratelimit.NewRateLimiter()
	t.Cleanup(limiter.Stop)
	rlPlugin := ratelimit.New(cfg.RateLimiting, keyStore, limiter)
	t.Cleanup(rlPlugin.Stop)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), rlPlugin)
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil)
	srv.ready.Store(true)
	t.Cleanup(func() { srv.Shutdown(context.Background()) })

	send := func() *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
			bytes.NewBufferString(`{"model":"gpt-4o","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`))
		req.Header.Set("Authorization", "Bearer "+rawKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	reqADone := make(chan *httptest.ResponseRecorder, 1)
	go func() { reqADone <- send() }()

	select {
	case <-retryEntered:
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for retry attempt 2 to enter upstream")
	}

	// While Request A is in retry attempt 2, Request A MUST still hold
	// primary's single concurrency lease — so Request B must be excluded from
	// primary and routed to backup (if Request A had dropped its hold after
	// attempt 0, Request B would hit primary instead).
	wB := send()
	if wB.Code != http.StatusOK || !strings.Contains(wB.Body.String(), "from-unused-backup") || backupHits.Load() != 1 {
		close(releaseRetry)
		t.Fatalf("req B during req A retry = %d %s (backupHits=%d), want 200 from-unused-backup (primary hold dropped after attempt 0!)",
			wB.Code, wB.Body.String(), backupHits.Load())
	}

	close(releaseRetry)
	if wA := <-reqADone; wA.Code != http.StatusOK {
		t.Fatalf("req A = %d %s, want 200", wA.Code, wA.Body.String())
	}
	if wC := send(); wC.Code != http.StatusOK || strings.Contains(wC.Body.String(), "from-unused-backup") {
		t.Fatalf("req C after req A completed = %d %s, want 200 from primary", wC.Code, wC.Body.String())
	}
}

// Regression test for Item 5: direct-call retries must roll back the failed
// attempt's provider hold so max_concurrent=1 does not self-deadlock on retry.
func TestProviderRateLimit_DirectCallRetryNoSelfDeadlock(t *testing.T) {
	var hits atomic.Int32
	up := startNamedMockOpenAI(t, "direct-retry", &hits, func(n int32) int {
		if n == 1 {
			return http.StatusBadGateway
		}
		return http.StatusOK
	}, nil)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.RateLimiting.Enabled = true
	cfg.Providers["only"] = config.ProviderConfig{
		BaseURL: up.URL + "/v1", APIKey: "k", APIFormat: "openai", Models: []string{"gpt-4o"},
		RateLimit: &config.ProviderRateLimitConfig{MaxConcurrent: 1},
	}
	rawKey := "sk-agentcc-direct-retry-0123456789abcdef"
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "internal", Key: rawKey, Owner: "svc", KeyType: "internal",
		Metadata: map[string]string{"org_id": "org-dr"},
	}}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	tenants := tenant.NewStore()
	_ = tenants.Set("org-dr", &tenant.OrgConfig{
		Routing: &tenant.RoutingConfig{
			Retry: &tenant.RetryConfig{Enabled: true, MaxRetries: 1, InitialDelay: "1ms", MaxDelay: "5ms"},
		},
	})
	limiter := ratelimit.NewRateLimiter()
	t.Cleanup(limiter.Stop)
	rlPlugin := ratelimit.New(cfg.RateLimiting, keyStore, limiter)
	t.Cleanup(rlPlugin.Stop)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), rlPlugin)
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), tenants, nil)
	srv.ready.Store(true)
	t.Cleanup(func() { srv.Shutdown(context.Background()) })

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
		bytes.NewBufferString(`{"model":"gpt-4o","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Authorization", "Bearer "+rawKey)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("direct retry with max_concurrent=1: %d %s, want 200 (self-deadlocked?)", w.Code, w.Body.String())
	}
	if hits.Load() != 2 {
		t.Errorf("upstream hits = %d, want 2", hits.Load())
	}
}

// Regression test for Item 6: executeOrgFailover keeps per-model circuit
// isolation (failing m-fail does not open m-ok's circuit) and checks per-model
// circuit breakers before burning provider RPM.
func TestProviderRateLimit_OrgFailoverPerModelCircuitIsolationAndNoRPMBurn(t *testing.T) {
	var p1FailHits, p1OkHits, p2Hits atomic.Int32
	p1Up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")
		if strings.Contains(string(body), `"m-fail"`) {
			p1FailHits.Add(1)
			w.WriteHeader(http.StatusInternalServerError)
			_, _ = io.WriteString(w, `{"error":{"message":"m-fail down","type":"server_error"}}`)
			return
		}
		p1OkHits.Add(1)
		_, _ = io.WriteString(w, `{"id":"ok","object":"chat.completion","created":1,"model":"m-ok","choices":[{"index":0,"message":{"role":"assistant","content":"from-p1-ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":5,"total_tokens":10}}`)
	}))
	t.Cleanup(p1Up.Close)
	p2Up := startNamedMockOpenAI(t, "p2", &p2Hits, nil, nil)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.RateLimiting.Enabled = true
	rawKey := "sk-agentcc-byok-cb-rl-0123456789abcdef"
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "customer-key", Key: rawKey, Owner: "cust", KeyType: "customer",
		Metadata: map[string]string{"org_id": "org-cb"},
	}}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	tenants := tenant.NewStore()
	_ = tenants.Set("org-cb", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"p1": {Enabled: true, APIKey: "k1", APIFormat: "openai", Models: []string{"m-fail", "m-ok"}},
			"p2": {Enabled: true, APIKey: "k2", APIFormat: "openai", Models: []string{"m-fail", "m-ok"}},
		},
		Routing: &tenant.RoutingConfig{
			Failover:       &tenant.FailoverConfig{Enabled: true, MaxAttempts: 2},
			CircuitBreaker: &tenant.CircuitBreakerConfig{Enabled: true, FailureThreshold: 2, Cooldown: "5m"},
		},
		RateLimiting: &tenant.RateLimitConfig{
			Enabled: true,
			Providers: map[string]*tenant.RateLimitBucket{
				// Allow 2 m-fail trips + 2 m-ok requests = 4 RPM total on p1;
				// skipped m-fail calls while p1|m-fail circuit is open MUST NOT burn RPM!
				"p1": {RPM: 4},
				"p2": {RPM: 20},
			},
		},
	})

	limiter := ratelimit.NewRateLimiter()
	t.Cleanup(limiter.Stop)
	rlPlugin := ratelimit.New(cfg.RateLimiting, keyStore, limiter)
	t.Cleanup(rlPlugin.Stop)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), rlPlugin)
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), tenants, nil)
	srv.handlers.orgProviderCache = providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"p1": {BaseURL: p1Up.URL + "/v1", APIFormat: "openai"},
		"p2": {BaseURL: p2Up.URL + "/v1", APIFormat: "openai"},
	}, false)
	t.Cleanup(srv.handlers.orgProviderCache.EvictAll)
	srv.ready.Store(true)
	t.Cleanup(func() { srv.Shutdown(context.Background()) })

	send := func(model string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
			bytes.NewBufferString(fmt.Sprintf(`{"model":%q,"max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`, model)))
		req.Header.Set("Authorization", "Bearer "+rawKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// 2 m-fail requests trip p1's per-model circuit (both fail over to p2).
	for i := 0; i < 2; i++ {
		if w := send("m-fail"); w.Code != http.StatusOK {
			t.Fatalf("m-fail trip #%d: %d %s", i+1, w.Code, w.Body.String())
		}
	}
	if p1FailHits.Load() != 2 {
		t.Fatalf("p1 m-fail hits = %d, want 2", p1FailHits.Load())
	}

	// Send 3 more m-fail requests: p1|m-fail circuit is OPEN so p1 must be skipped
	// BEFORE consuming p1's RPM (otherwise p1's RPM=4 would be exhausted!).
	for i := 0; i < 3; i++ {
		if w := send("m-fail"); w.Code != http.StatusOK {
			t.Fatalf("m-fail while circuit open #%d: %d %s", i+1, w.Code, w.Body.String())
		}
	}
	if p1FailHits.Load() != 2 {
		t.Fatalf("p1 m-fail called while circuit open: hits=%d, want 2", p1FailHits.Load())
	}

	// Now 2 m-ok requests MUST both hit p1 (proving m-ok's circuit stayed closed
	// AND p1 still had its 2 remaining RPM slots!).
	for i := 0; i < 2; i++ {
		w := send("m-ok")
		if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "from-p1-ok") {
			t.Fatalf("m-ok #%d: %d %s, want 200 from-p1-ok", i+1, w.Code, w.Body.String())
		}
	}
	if p1OkHits.Load() != 2 {
		t.Errorf("p1 m-ok hits = %d, want 2", p1OkHits.Load())
	}
}

// Regression test for [a1]: BYOK org traffic targeting a provider named "openai"
// must NEVER consume or get refused by the operator's providers.openai.rate_limit
// bucket, and saturating the operator bucket must not affect BYOK org traffic.
func TestProviderRateLimit_BYOKTrafficIsolatedFromOperatorProviderBucket(t *testing.T) {
	var opHits, byokHits atomic.Int32
	opUp := startNamedMockOpenAI(t, "operator-openai", &opHits, nil, nil)
	byokUp := startNamedMockOpenAI(t, "byok-openai", &byokHits, nil, nil)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.RateLimiting.Enabled = true
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: opUp.URL + "/v1", APIKey: "op-key", APIFormat: "openai", Models: []string{"gpt-4o"},
		RateLimit: &config.ProviderRateLimitConfig{RPM: 1},
	}
	managedKey := "sk-agentcc-managed-iso-0123456789abcdef"
	byokKey := "sk-agentcc-byok-iso-0123456789abcdef"
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "managed", Key: managedKey, Owner: "svc", KeyType: "internal"},
		{Name: "byok", Key: byokKey, Owner: "cust", KeyType: "customer", Metadata: map[string]string{"org_id": "org-byok-iso"}},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	tenants := tenant.NewStore()
	_ = tenants.Set("org-byok-iso", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"openai": {Enabled: true, APIKey: "cust-openai-key", APIFormat: "openai", Models: []string{"gpt-4o"}},
		},
	})

	limiter := ratelimit.NewRateLimiter()
	t.Cleanup(limiter.Stop)
	rlPlugin := ratelimit.New(cfg.RateLimiting, keyStore, limiter)
	t.Cleanup(rlPlugin.Stop)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), rlPlugin)
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), tenants, nil)
	srv.handlers.orgProviderCache = providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"openai": {BaseURL: byokUp.URL + "/v1", APIFormat: "openai"},
	}, false)
	t.Cleanup(srv.handlers.orgProviderCache.EvictAll)
	srv.ready.Store(true)
	t.Cleanup(func() { srv.Shutdown(context.Background()) })

	send := func(k string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
			bytes.NewBufferString(`{"model":"gpt-4o","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`))
		req.Header.Set("Authorization", "Bearer "+k)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// 3 BYOK calls on "openai" must all succeed and never burn operator's RPM=1.
	for i := 0; i < 3; i++ {
		if w := send(byokKey); w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "from-byok-openai") {
			t.Fatalf("BYOK req #%d: %d %s, want 200 from-byok-openai", i+1, w.Code, w.Body.String())
		}
	}
	// Managed req #1 succeeds (operator RPM=1 was untouched by BYOK!); managed req #2 gets 429.
	if w := send(managedKey); w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "from-operator-openai") {
		t.Fatalf("managed req #1: %d %s, want 200 from-operator-openai", w.Code, w.Body.String())
	}
	if w := send(managedKey); w.Code != http.StatusTooManyRequests {
		t.Fatalf("managed req #2: %d %s, want 429 from operator RPM=1", w.Code, w.Body.String())
	}
	// Even with operator's "openai" bucket saturated, BYOK req #4 still succeeds!
	if w := send(byokKey); w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "from-byok-openai") {
		t.Fatalf("BYOK req #4 while operator saturated: %d %s, want 200 from-byok-openai", w.Code, w.Body.String())
	}
	if byokHits.Load() != 4 || opHits.Load() != 1 {
		t.Errorf("hits = byok:%d op:%d, want 4 and 1", byokHits.Load(), opHits.Load())
	}
}

// Regression test for [a2]: gateway-local provider-capacity 429s must never
// cool down an account pool entry, and in-request pool failover hops must
// enforce provider rate limits (never bypassing them via raw callChat).
func TestProviderRateLimit_Gateway429NeverPoisonsAccountPoolAndPoolHopEnforcesLimit(t *testing.T) {
	var acct1Calls, acct2Calls atomic.Int32
	var forceUpstream429Key atomic.Value
	forceUpstream429Key.Store("")

	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/chat/completions") {
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"object":"list","data":[]}`)
			return
		}
		tok := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
		switch tok {
		case "oa-pool-rl-acct1":
			acct1Calls.Add(1)
		case "oa-pool-rl-acct2":
			acct2Calls.Add(1)
		}
		if tok == forceUpstream429Key.Load().(string) {
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Retry-After", "30")
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = io.WriteString(w, `{"error":{"message":"upstream rate limited","type":"rate_limit_error"}}`)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"pool-ok","object":"chat.completion","created":1,"model":"grok-4.5","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":10,"total_tokens":20}}`)
	}))
	t.Cleanup(up.Close)

	setupPoolServer := func(orgID string, rpm int) (*Server, string, string, string) {
		cfg := config.DefaultConfig()
		cfg.Auth.Enabled = true
		cfg.RateLimiting.Enabled = true
		cfg.Providers["xai"] = config.ProviderConfig{
			BaseURL: up.URL + "/v1", APIKey: "op-unused", APIFormat: "openai", Models: []string{"grok-4.5"},
		}
		rawKey := "sk-agentcc-pool-" + orgID + "-0123456789abcdef"
		cfg.Auth.Keys = []config.AuthKeyConfig{{
			Name: "pool-key", Key: rawKey, Owner: "admin", KeyType: "customer",
			Metadata: map[string]string{"org_id": orgID},
		}}
		registry, err := providers.NewRegistry(cfg)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { registry.Close() })
		keyStore := auth.NewKeyStore(cfg.Auth)
		tenants := tenant.NewStore()
		_ = tenants.Set(orgID, &tenant.OrgConfig{
			RateLimiting: &tenant.RateLimitConfig{
				Enabled:   true,
				Providers: map[string]*tenant.RateLimitBucket{"xai": {RPM: rpm}},
			},
		})
		limiter := ratelimit.NewRateLimiter()
		t.Cleanup(limiter.Stop)
		rlPlugin := ratelimit.New(cfg.RateLimiting, keyStore, limiter)
		t.Cleanup(rlPlugin.Stop)
		engine := pipeline.NewEngine(authplugin.New(keyStore, true), rlPlugin)
		srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), tenants, nil)
		srv.handlers.allowConfigBaseURLForOAuth = true
		srv.ready.Store(true)
		t.Cleanup(func() { srv.Shutdown(context.Background()) })

		caller := accountpool.Caller{WorkspaceID: orgID, UserID: "admin", IsAdmin: true}
		fb := false
		strat := accountpool.StrategyPriorityFallback
		if _, err := srv.accountPoolMgr.UpdatePolicy(caller, accountpool.UpdatePolicyRequest{
			FallbackToBYOK: &fb, Strategy: &strat,
		}); err != nil {
			t.Fatalf("UpdatePolicy: %v", err)
		}
		a1, err := srv.accountPoolMgr.CreateAccount(caller, accountpool.CreateAccountRequest{
			Provider: "xai", Label: "Primary", AuthType: accountpool.AuthTypeOAuth2,
			Scope: accountpool.ScopeWorkspacePool, OAuthAccessToken: "oa-pool-rl-acct1",
			Models: []string{"grok-4.5"}, Priority: 1,
		})
		if err != nil {
			t.Fatalf("CreateAccount a1: %v", err)
		}
		a2, err := srv.accountPoolMgr.CreateAccount(caller, accountpool.CreateAccountRequest{
			Provider: "xai", Label: "Backup", AuthType: accountpool.AuthTypeOAuth2,
			Scope: accountpool.ScopeWorkspacePool, OAuthAccessToken: "oa-pool-rl-acct2",
			Models: []string{"grok-4.5"}, Priority: 2,
		})
		if err != nil {
			t.Fatalf("CreateAccount a2: %v", err)
		}
		return srv, rawKey, a1.ID, a2.ID
	}

	send := func(srv *Server, k string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
			bytes.NewBufferString(`{"model":"grok-4.5","messages":[{"role":"user","content":"hi"}]}`))
		req.Header.Set("Authorization", "Bearer "+k)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// Case 1: gateway's own provider RPM=1 refuses req #2 -> must NOT cool down acct1 or hop to acct2.
	srv1, k1, a1ID, a2ID := setupPoolServer("org-pool-nopoison", 1)
	if w := send(srv1, k1); w.Code != http.StatusOK {
		t.Fatalf("case 1 req #1: %d %s, want 200", w.Code, w.Body.String())
	}
	if w := send(srv1, k1); w.Code != http.StatusTooManyRequests || w.Header().Get("x-agentcc-ratelimit-scope") != "provider:xai" {
		t.Fatalf("case 1 req #2: %d scope=%q %s, want 429 provider:xai", w.Code, w.Header().Get("x-agentcc-ratelimit-scope"), w.Body.String())
	}
	if srv1.accountPoolMgr.Quota().IsResting(a1ID, "grok-4.5") || srv1.accountPoolMgr.Quota().IsResting(a2ID, "grok-4.5") {
		t.Fatalf("gateway local 429 poisoned account pool cooldown: a1=%v a2=%v",
			srv1.accountPoolMgr.Quota().IsResting(a1ID, "grok-4.5"), srv1.accountPoolMgr.Quota().IsResting(a2ID, "grok-4.5"))
	}
	if acct2Calls.Load() != 0 {
		t.Fatalf("gateway local 429 triggered bogus pool failover to acct2 (calls=%d)", acct2Calls.Load())
	}

	// Case 2: upstream 429 on acct1 triggers pool hop to acct2, which MUST
	// enforce provider xai RPM=1 (blocking the hop rather than bypassing RL).
	acct1Calls.Store(0)
	acct2Calls.Store(0)
	forceUpstream429Key.Store("oa-pool-rl-acct1")
	srv2, k2, b1ID, b2ID := setupPoolServer("org-pool-hoprl", 1)
	w := send(srv2, k2)
	if w.Code != http.StatusTooManyRequests || w.Header().Get("x-agentcc-ratelimit-scope") != "provider:xai" {
		t.Fatalf("case 2 pool hop should be blocked by provider xai RPM=1: got %d scope=%q %s",
			w.Code, w.Header().Get("x-agentcc-ratelimit-scope"), w.Body.String())
	}
	if acct1Calls.Load() != 1 || acct2Calls.Load() != 0 {
		t.Fatalf("case 2 hits = acct1:%d acct2:%d, want 1 and 0 (hop bypassed provider RL!)", acct1Calls.Load(), acct2Calls.Load())
	}
	if !srv2.accountPoolMgr.Quota().IsResting(b1ID, "grok-4.5") {
		t.Errorf("acct1 should be cooling after real upstream 429")
	}
	if srv2.accountPoolMgr.Quota().IsResting(b2ID, "grok-4.5") {
		t.Errorf("acct2 must NOT be cooling after gateway-local 429 blocked the hop")
	}
}

// Regression test for r2: when a pooled primary fails (5xx) and model fallback
// routes to a managed operator provider, stale account_pool_id metadata on rc
// must NOT cause isOrgOwnedProvider to bypass the operator's provider rate limit.
func TestProviderRateLimit_PoolToManagedModelFallbackEnforcesOperatorLimit(t *testing.T) {
	var poolHits, managedHits atomic.Int32
	poolUp := startNamedMockOpenAI(t, "pooled-xai", &poolHits, func(int32) int {
		return http.StatusBadGateway
	}, nil)
	managedUp := startNamedMockOpenAI(t, "managed-openai", &managedHits, nil, nil)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.RateLimiting.Enabled = true
	cfg.Providers["xai"] = config.ProviderConfig{
		BaseURL: poolUp.URL + "/v1", APIKey: "op-unused", APIFormat: "openai", Models: []string{"grok-4.5"},
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: managedUp.URL + "/v1", APIKey: "op-openai", APIFormat: "openai", Models: []string{"gpt-4o"},
		RateLimit: &config.ProviderRateLimitConfig{RPM: 1},
	}
	rawKey := "sk-agentcc-pool-to-managed-0123456789abcdef"
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "internal-pool", Key: rawKey, Owner: "admin", KeyType: "internal",
		Metadata: map[string]string{"org_id": "org-pool-fb"},
	}}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	tenants := tenant.NewStore()
	_ = tenants.Set("org-pool-fb", &tenant.OrgConfig{
		Routing: &tenant.RoutingConfig{
			FallbackEnabled: true,
			ModelFallbacks:  map[string][]string{"grok-4.5": {"gpt-4o"}},
		},
	})

	limiter := ratelimit.NewRateLimiter()
	t.Cleanup(limiter.Stop)
	rlPlugin := ratelimit.New(cfg.RateLimiting, keyStore, limiter)
	t.Cleanup(rlPlugin.Stop)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), rlPlugin)
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), tenants, nil)
	srv.handlers.allowConfigBaseURLForOAuth = true
	srv.ready.Store(true)
	t.Cleanup(func() { srv.Shutdown(context.Background()) })

	caller := accountpool.Caller{WorkspaceID: "org-pool-fb", UserID: "admin", IsAdmin: true}
	fb := false
	strat := accountpool.StrategyPriorityFallback
	if _, err := srv.accountPoolMgr.UpdatePolicy(caller, accountpool.UpdatePolicyRequest{
		FallbackToBYOK: &fb, Strategy: &strat,
	}); err != nil {
		t.Fatalf("UpdatePolicy: %v", err)
	}
	if _, err := srv.accountPoolMgr.CreateAccount(caller, accountpool.CreateAccountRequest{
		Provider: "xai", Label: "Primary", AuthType: accountpool.AuthTypeOAuth2,
		Scope: accountpool.ScopeWorkspacePool, OAuthAccessToken: "oa-pool-fb-1",
		Models: []string{"grok-4.5"}, Priority: 1,
	}); err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}

	send := func(model string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
			bytes.NewBufferString(fmt.Sprintf(`{"model":%q,"max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`, model)))
		req.Header.Set("Authorization", "Bearer "+rawKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// Req #1: pooled xai fails 502 -> falls back to managed openai (gpt-4o) -> 200, spending operator RPM=1.
	w1 := send("grok-4.5")
	if w1.Code != http.StatusOK || !strings.Contains(w1.Body.String(), "from-managed-openai") {
		t.Fatalf("req #1 (pool->managed fallback): %d %s, want 200 from-managed-openai", w1.Code, w1.Body.String())
	}
	// Req #2: pooled xai fails 502 -> fallback to managed openai MUST be refused by operator RPM=1
	// (chainError surfaces primary's 502; managedHits must stay 1, never succeeding 200!).
	w2 := send("grok-4.5")
	if w2.Code == http.StatusOK {
		t.Fatalf("req #2 (managed fallback over operator RPM=1) unexpectedly succeeded: %d %s", w2.Code, w2.Body.String())
	}
	if managedHits.Load() != 1 {
		t.Fatalf("managed openai hits = %d, want 1 (operator RPM=1 bypassed on pool->managed fallback!)", managedHits.Load())
	}
	// Req #3: direct managed gpt-4o call gets 429 provider:openai, proving Req #1's
	// pool->managed fallback charged the operator {prov:openai} bucket.
	w3 := send("gpt-4o")
	if w3.Code != http.StatusTooManyRequests || w3.Header().Get("x-agentcc-ratelimit-scope") != "provider:openai" {
		t.Fatalf("req #3 (direct managed gpt-4o after fallback spent RPM=1): %d scope=%q %s, want 429 provider:openai",
			w3.Code, w3.Header().Get("x-agentcc-ratelimit-scope"), w3.Body.String())
	}
}
