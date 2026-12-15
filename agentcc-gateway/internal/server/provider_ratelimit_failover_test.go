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

	// Request 1 succeeds on one provider; Request 2 fails over to the other
	// provider when the first hits RPM=1; Request 3 gets HTTP 429 (not 503!)
	// because every candidate provider is at capacity.
	w1 := send()
	if w1.Code != http.StatusOK {
		t.Fatalf("req #1: %d %s, want 200", w1.Code, w1.Body.String())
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
	if !strings.Contains(rendered, `agentcc_ratelimit_provider_fallback_total{dimension="rpm",provider="primary"} 1`) &&
		!strings.Contains(rendered, `agentcc_ratelimit_provider_fallback_total{dimension="rpm",provider="backup"} 1`) {
		t.Errorf("prometheus metrics missing single actual provider fallback:\n%s", rendered)
	}
	if strings.Contains(rendered, `agentcc_ratelimit_provider_fallback_total{dimension="rpm",provider="primary"} 2`) ||
		strings.Contains(rendered, `agentcc_ratelimit_provider_fallback_total{dimension="rpm",provider="backup"} 2`) {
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
			Enabled: true,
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
