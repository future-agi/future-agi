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
		if !strings.HasSuffix(r.URL.Path, "/chat/completions") {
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
	if !strings.Contains(rendered, "agentcc_ratelimit_provider_fallback_total") {
		t.Errorf("prometheus metrics missing agentcc_ratelimit_provider_fallback_total:\n%s", rendered)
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
