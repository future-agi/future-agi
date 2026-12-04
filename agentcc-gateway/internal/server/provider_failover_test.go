package server

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// creditedAdaptiveServer is adaptiveServer whose pipeline runs the auth and
// credits plugins on the key store the handlers use, as in the gateway, so a
// managed key's requests need a positive credit balance. Every request must
// carry one of cfg.Auth.Keys.
func creditedAdaptiveServer(t *testing.T, cfg *config.Config) (*Server, *httptest.Server) {
	t.Helper()
	keys := auth.NewKeyStore(cfg.Auth)
	srv, gateway := adaptiveServer(t, cfg, authplugin.New(keys, true), credits.New(true, keys))
	srv.handlers.keyStore = keys
	return srv, gateway
}

// A route may list an operator target before the org's eligible target.
// Refusing the first target must leave the attempt available for the second.
// A lock to the operator target is refused for the byok key and accepted for a
// managed key with credits.
func TestOrgOnlyFailoverTargetEligibility(t *testing.T) {
	for _, stream := range []bool{false, true} {
		for _, scenario := range []string{"override-b", "no-override", "only-a", "locked-a", "locked-a-managed"} {
			t.Run(fmt.Sprintf("%s/stream=%t", scenario, stream), func(t *testing.T) {
				var operatorACalls, operatorBCalls, orgBCalls atomic.Int64
				operatorA := adaptiveUpstream(t, false, 0, &operatorACalls)
				operatorB := adaptiveUpstream(t, false, 0, &operatorBCalls)
				orgB := adaptiveUpstream(t, false, 0, &orgBCalls)
				cfg := config.DefaultConfig()
				cfg.Providers = map[string]config.ProviderConfig{
					"a": {BaseURL: operatorA.URL, APIFormat: "openai", Models: []string{"adaptive-sample"}},
					"b": {BaseURL: operatorB.URL, APIFormat: "openai", Models: []string{"adaptive-sample"}},
				}
				cfg.Auth.Keys = []config.AuthKeyConfig{
					{Name: "synthetic-org", Key: "synthetic-org-probe", KeyType: "byok", Metadata: map[string]string{"org_id": "synthetic-org"}},
					{Name: "synthetic-managed", Key: "synthetic-managed-probe", KeyType: "managed", CreditBalance: 5, Metadata: map[string]string{"org_id": "synthetic-org"}},
				}
				cfg.Routing = config.RoutingConfig{
					DefaultStrategy: "least-latency",
					Targets: map[string][]config.RoutingTargetConfig{
						"adaptive-sample": {{Provider: "a"}, {Provider: "b"}},
					},
					Failover:       config.FailoverConfig{Enabled: true, MaxAttempts: 1},
					ProviderLock:   config.ProviderLockConfig{Enabled: true},
					CircuitBreaker: config.CircuitBreakerConfig{Enabled: true, FailureThreshold: 1, Cooldown: time.Hour},
				}
				if scenario == "only-a" {
					cfg.Routing.Targets["adaptive-sample"] = []config.RoutingTargetConfig{{Provider: "a"}}
				}
				srv, gateway := creditedAdaptiveServer(t, cfg)
				// Seed the strategy before the request to make a the first target.
				srv.handlers.registry.Router().RecordLatency("a", time.Millisecond)
				srv.handlers.registry.Router().RecordLatency("b", 2*time.Millisecond)
				store := tenant.NewStore()
				orgConfig := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{}}
				if scenario != "no-override" && scenario != "only-a" {
					orgConfig.Providers["b"] = &tenant.ProviderConfig{Enabled: true, APIKey: "synthetic-org-key", Models: []string{"adaptive-sample"}}
				}
				store.Set("synthetic-org", orgConfig)
				orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
					"b": {BaseURL: orgB.URL, APIFormat: "openai", Models: []string{"adaptive-sample"}},
				}, false)
				t.Cleanup(orgCache.EvictAll)
				srv.handlers.tenantStore, srv.handlers.orgProviderCache = store, orgCache
				headers := make(http.Header)
				key := "synthetic-org-probe"
				switch scenario {
				case "locked-a":
					headers = http.Header{"X-Agentcc-Provider-Lock": {"a"}}
				case "locked-a-managed":
					headers = http.Header{"X-Agentcc-Provider-Lock": {"a"}}
					key = "synthetic-managed-probe"
				}
				status, body := adaptiveHTTP(t, gateway, "adaptive-sample", key, stream, headers)
				switch scenario {
				case "override-b":
					if status != http.StatusOK || !strings.Contains(body, "synthetic response") || orgBCalls.Load() != 1 {
						t.Fatalf("eligible b not used: status=%d body=%s org_b_calls=%d", status, body, orgBCalls.Load())
					}
				case "no-override", "only-a":
					if status != http.StatusForbidden || !strings.Contains(body, "not available for this API key") {
						t.Fatalf("no eligible target: status=%d body=%s", status, body)
					}
				case "locked-a":
					// The org has no credentials for a, so the byok key's lock is
					// refused.
					if status != http.StatusForbidden || !strings.Contains(body, "provider_lock_not_allowed") {
						t.Fatalf("byok lock to operator a: status=%d body=%s", status, body)
					}
				case "locked-a-managed":
					// A managed key with credits is served by the operator's a.
					if status != http.StatusOK || !strings.Contains(body, "synthetic response") || operatorACalls.Load() != 1 {
						t.Fatalf("managed lock to operator a: status=%d body=%s calls=%d", status, body, operatorACalls.Load())
					}
				}
				if scenario != "locked-a-managed" && operatorACalls.Load() != 0 {
					t.Fatalf("operator a called: %d", operatorACalls.Load())
				}
				if operatorBCalls.Load() != 0 || (scenario != "override-b" && orgBCalls.Load() != 0) {
					t.Fatalf("unexpected b calls: operator=%d org=%d", operatorBCalls.Load(), orgBCalls.Load())
				}
				wantSamples := int64(0)
				if scenario == "locked-a-managed" {
					wantSamples = 1
				}
				if health := srv.handlers.healthMonitor.GetHealth("a"); health.ErrorCount != 0 || health.RequestCount != wantSamples || health.CircuitState != "closed" {
					t.Fatalf("a breaker outcome: %+v; want samples=%d", health, wantSamples)
				}
			})
		}
	}
}

func TestAdaptiveOperatorBreakerWithTenantProviders(t *testing.T) {
	for _, strategy := range []string{"adaptive", "round-robin"} {
		for _, stream := range []bool{false, true} {
			for _, entry := range []string{"unrelated-disabled", "unrelated-enabled", "same-disabled", "same-no-credentials", "internal-ignores-override"} {
				t.Run(fmt.Sprintf("%s/stream=%t/%s", strategy, stream, entry), func(t *testing.T) {
					var fastCalls, slowCalls atomic.Int64
					fast := adaptiveUpstream(t, false, time.Millisecond, &fastCalls)
					slow := adaptiveUpstream(t, true, time.Millisecond, &slowCalls)
					cfg := config.DefaultConfig()
					cfg.Providers = map[string]config.ProviderConfig{
						"fast": {BaseURL: fast.URL, APIFormat: "openai", Models: []string{"adaptive-sample"}},
						"slow": {BaseURL: slow.URL, APIFormat: "openai", Models: []string{"adaptive-sample"}},
					}
					cfg.Routing = adaptiveRoutingConfig()
					cfg.Routing.DefaultStrategy = strategy
					cfg.Routing.Adaptive.UpdateInterval = time.Hour
					cfg.Routing.ProviderLock = config.ProviderLockConfig{Enabled: true}
					cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2}
					cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{Enabled: true, FailureThreshold: 1, Cooldown: time.Hour}
					keyType := "byok"
					if entry == "internal-ignores-override" {
						keyType = "internal"
					}
					cfg.Auth.Keys = []config.AuthKeyConfig{
						{Name: "synthetic-breaker", Key: "synthetic-breaker-probe", KeyType: keyType, Metadata: map[string]string{"org_id": "synthetic-org"}},
						{Name: "synthetic-managed", Key: "synthetic-managed-probe", KeyType: "managed", CreditBalance: 5, Metadata: map[string]string{"org_id": "synthetic-org"}},
					}
					srv, gateway := creditedAdaptiveServer(t, cfg)
					id := "unrelated"
					pcfg := &tenant.ProviderConfig{Enabled: false, APIKey: "synthetic-provider-key", Models: []string{"different-model"}}
					switch entry {
					case "unrelated-enabled":
						pcfg.Enabled = true
					case "same-disabled":
						id = "slow"
					case "same-no-credentials":
						id, pcfg.Enabled, pcfg.APIKey = "slow", true, ""
					case "internal-ignores-override":
						id, pcfg.Enabled = "slow", true
					}
					store := tenant.NewStore()
					store.Set("synthetic-org", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{id: pcfg}})
					orgCache := providers.NewOrgProviderCache(cfg.Providers, false)
					t.Cleanup(orgCache.EvictAll)
					srv.handlers.tenantStore, srv.handlers.orgProviderCache = store, orgCache
					// No entry gives the org credentials for slow or fast, so a byok
					// key's lock to either operator provider is refused. A managed
					// key with credits in the same org may lock to them.
					probe := "synthetic-breaker-probe"
					if keyType != "internal" {
						for _, lock := range []string{"slow", "fast"} {
							status, body := adaptiveHTTP(t, gateway, "adaptive-sample", probe, stream, http.Header{"X-Agentcc-Provider-Lock": {lock}})
							if status != http.StatusForbidden || !strings.Contains(body, "provider_lock_not_allowed") {
								t.Fatalf("byok lock to operator %s: status=%d body=%s", lock, status, body)
							}
						}
						if slowCalls.Load() != 0 || fastCalls.Load() != 0 {
							t.Fatalf("refused locks reached operators: slow=%d fast=%d", slowCalls.Load(), fastCalls.Load())
						}
						probe = "synthetic-managed-probe"
					}
					// Prime slow on the routed model with its own lock so operator
					// admission and credential selection still run through failover.
					status, body := adaptiveHTTP(t, gateway, "adaptive-sample", probe, stream, http.Header{"X-Agentcc-Provider-Lock": {"slow"}})
					if status != http.StatusBadGateway || !strings.Contains(body, "synthetic upstream unavailable") {
						t.Fatalf("operator slow priming: status=%d body=%s", status, body)
					}
					for i := 0; i < 4; i++ {
						status, body := adaptiveHTTP(t, gateway, "adaptive-sample", probe, stream, http.Header{"X-Agentcc-Provider-Lock": {"fast"}})
						if status != http.StatusOK || !strings.Contains(body, "synthetic response") {
							t.Fatalf("operator failover response: status=%d missing_content=%t", status, !strings.Contains(body, "synthetic response"))
						}
					}
					health := srv.handlers.healthMonitor.GetHealth("slow")
					if slowCalls.Load() != 1 || health.ErrorCount != 1 || health.CircuitState != "open" || health.Healthy {
						t.Fatalf("operator breaker bypassed by tenant config: calls=%d errors=%d circuit=%s healthy=%t", slowCalls.Load(), health.ErrorCount, health.CircuitState, health.Healthy)
					}
					if fastCalls.Load() != 4 {
						t.Fatalf("successful operator attempts=%d want=4", fastCalls.Load())
					}
				})
			}
		}
	}
}

func TestAdaptiveMixedOperatorOrgBreakers(t *testing.T) {
	for _, strategy := range []string{"adaptive", "round-robin"} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", strategy, stream), func(t *testing.T) {
				var globalFastCalls, globalSlowCalls, orgCalls atomic.Int64
				fast := adaptiveUpstream(t, false, time.Millisecond, &globalFastCalls)
				slow := adaptiveUpstream(t, true, time.Millisecond, &globalSlowCalls)
				org := adaptiveUpstream(t, true, time.Millisecond, &orgCalls)
				cfg := config.DefaultConfig()
				cfg.Providers = map[string]config.ProviderConfig{
					"fast": {BaseURL: fast.URL, APIFormat: "openai", Models: []string{"adaptive-sample"}},
					"slow": {BaseURL: slow.URL, APIFormat: "openai", Models: []string{"adaptive-sample"}},
				}
				cfg.Auth.Keys = []config.AuthKeyConfig{
					{Name: "synthetic-mixed", Key: "synthetic-mixed-probe", KeyType: "byok", Metadata: map[string]string{"org_id": "synthetic-org"}},
					{Name: "synthetic-managed", Key: "synthetic-managed-probe", KeyType: "managed", CreditBalance: 5, Metadata: map[string]string{"org_id": "synthetic-org"}},
				}
				cfg.Routing = adaptiveRoutingConfig()
				cfg.Routing.DefaultStrategy = strategy
				cfg.Routing.Adaptive.UpdateInterval = time.Hour
				cfg.Routing.ProviderLock = config.ProviderLockConfig{Enabled: true}
				cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2}
				cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{Enabled: true, FailureThreshold: 1, Cooldown: time.Hour}
				srv, gateway := creditedAdaptiveServer(t, cfg)
				store := tenant.NewStore()
				store.Set("synthetic-org", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
					"fast": {Enabled: true, APIKey: "synthetic-provider-key", Models: []string{"different-model"}},
				}})
				orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
					"fast": {BaseURL: org.URL, APIFormat: "openai", Models: []string{"different-model"}},
				}, false)
				t.Cleanup(orgCache.EvictAll)
				srv.handlers.tenantStore, srv.handlers.orgProviderCache = store, orgCache
				// The org has no credentials for slow, so its byok key cannot lock
				// to it.
				status, body := adaptiveHTTP(t, gateway, "adaptive-sample", "synthetic-mixed-probe", stream, http.Header{"X-Agentcc-Provider-Lock": {"slow"}})
				if status != http.StatusForbidden || !strings.Contains(body, "provider_lock_not_allowed") || globalSlowCalls.Load() != 0 {
					t.Fatalf("byok key lock to operator slow: status=%d calls=%d body=%s", status, globalSlowCalls.Load(), body)
				}
				// Establish the operator failure with the org's managed key, which
				// may lock to the operator's slow while it has credits; the
				// following accepted fast lock exercises only the org's fast
				// credential.
				status, body = adaptiveHTTP(t, gateway, "adaptive-sample", "synthetic-managed-probe", stream, http.Header{"X-Agentcc-Provider-Lock": {"slow"}})
				if status != http.StatusBadGateway || !strings.Contains(body, "synthetic upstream unavailable") {
					t.Fatalf("mixed operator priming: status=%d body=%s", status, body)
				}
				for i := 0; i < 3; i++ {
					status, body := adaptiveHTTP(t, gateway, "adaptive-sample", "synthetic-mixed-probe", stream, http.Header{"X-Agentcc-Provider-Lock": {"fast"}})
					if i == 0 && (status != http.StatusBadGateway || !strings.Contains(body, "synthetic upstream unavailable")) {
						t.Fatalf("mixed failover response: status=%d missing_error=%t", status, !strings.Contains(body, "synthetic upstream unavailable"))
					}
					// Both breakers are open now: the org's for its own fast key
					// and the operator's for slow. Nothing is called.
					if i > 0 && status != http.StatusServiceUnavailable {
						t.Fatalf("request %d with every breaker open: status=%d", i, status)
					}
				}
				globalHealth := srv.handlers.healthMonitor.GetHealth("slow")
				if globalSlowCalls.Load() != 1 || globalHealth.ErrorCount != 1 || globalHealth.CircuitState != "open" {
					t.Fatalf("mixed attempt lost operator breaker: calls=%d errors=%d circuit=%s", globalSlowCalls.Load(), globalHealth.ErrorCount, globalHealth.CircuitState)
				}
				// The org's own key failed once, which opens its own breaker
				// (threshold 1), so later requests skip it instead of burning
				// an attempt. The operator's fast stays untouched.
				orgHealth := srv.handlers.healthMonitor.GetHealth("fast")
				if orgCalls.Load() != 1 || globalFastCalls.Load() != 0 || orgHealth.RequestCount != 0 || orgHealth.CircuitState != "closed" {
					t.Fatalf("org attempt contaminated operator state: org_calls=%d global_calls=%d samples=%d circuit=%s", orgCalls.Load(), globalFastCalls.Load(), orgHealth.RequestCount, orgHealth.CircuitState)
				}
			})
		}
	}
}

// An org override instance has its own registry ID (<provider>_org_<org>).
// The response header, request logs, metrics and price lookups must still
// name the routing target, in streaming and non-streaming alike.
func TestAdaptiveOrgFailoverReportsRoutingProvider(t *testing.T) {
	for _, strategy := range []string{"adaptive", "round-robin"} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", strategy, stream), func(t *testing.T) {
				var globalFastCalls, globalSlowCalls, orgCalls atomic.Int64
				fast := adaptiveUpstream(t, false, time.Millisecond, &globalFastCalls)
				slow := adaptiveUpstream(t, true, time.Millisecond, &globalSlowCalls)
				org := adaptiveUpstream(t, false, time.Millisecond, &orgCalls)
				cfg := config.DefaultConfig()
				cfg.Providers = map[string]config.ProviderConfig{
					"fast": {BaseURL: fast.URL, APIFormat: "openai", Models: []string{"adaptive-sample"}},
					"slow": {BaseURL: slow.URL, APIFormat: "openai", Models: []string{"adaptive-sample"}},
				}
				cfg.Auth.Keys = []config.AuthKeyConfig{
					{Name: "synthetic-org", Key: "synthetic-org-probe", KeyType: "byok", Metadata: map[string]string{"org_id": "synthetic-org"}},
					{Name: "synthetic-global", Key: "synthetic-global-probe", KeyType: "internal"},
				}
				cfg.Routing = adaptiveRoutingConfig()
				cfg.Routing.DefaultStrategy = strategy
				cfg.Routing.Adaptive.UpdateInterval = time.Hour
				cfg.Routing.ProviderLock = config.ProviderLockConfig{Enabled: true}
				cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2}
				cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{Enabled: true, FailureThreshold: 1, Cooldown: time.Hour}
				srv, gateway := adaptiveServer(t, cfg)
				store := tenant.NewStore()
				store.Set("synthetic-org", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
					"fast": {Enabled: true, APIKey: "synthetic-provider-key", Models: []string{"different-model"}},
				}})
				orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
					"fast": {BaseURL: org.URL, APIFormat: "openai", Models: []string{"different-model"}},
				}, false)
				t.Cleanup(orgCache.EvictAll)
				srv.handlers.tenantStore, srv.handlers.orgProviderCache = store, orgCache
				srv.handlers.keyStore = auth.NewKeyStore(cfg.Auth)
				// One operator sample on fast, so "unchanged" has something to compare.
				if status, _ := adaptiveHTTP(t, gateway, "fast/adaptive-sample", "synthetic-global-probe", false); status != http.StatusOK {
					t.Fatalf("operator priming: status=%d", status)
				}
				before := srv.handlers.healthMonitor.GetHealth("fast")
				if globalFastCalls.Load() != 1 || before.RequestCount != 1 || before.ErrorCount != 0 {
					t.Fatalf("operator priming: calls=%d samples=%d errors=%d", globalFastCalls.Load(), before.RequestCount, before.ErrorCount)
				}
				slowBefore := globalSlowCalls.Load()
				for i := 0; i < 4; i++ {
					status, body, header := adaptiveHTTPResponse(t, gateway, "adaptive-sample", "synthetic-org-probe", stream, http.Header{"X-Agentcc-Provider-Lock": {"fast"}})
					if status != http.StatusOK || !strings.Contains(body, "synthetic response") {
						t.Fatalf("org failover response: status=%d missing_content=%t", status, !strings.Contains(body, "synthetic response"))
					}
					if got := header.Get("x-agentcc-provider"); got != "fast" {
						t.Fatalf("org instance reported as x-agentcc-provider=%q, want routing ID %q", got, "fast")
					}
				}
				after := srv.handlers.healthMonitor.GetHealth("fast")
				if orgCalls.Load() != 4 || globalFastCalls.Load() != 1 || after.RequestCount != before.RequestCount || after.ErrorCount != before.ErrorCount || after.LatencyEWMAMs != before.LatencyEWMAMs || after.CircuitState != before.CircuitState || after.Healthy != before.Healthy {
					t.Fatalf("org successes changed operator fast: org_calls=%d global_calls=%d samples=%d->%d errors=%d->%d latency=%d->%d circuit=%s->%s", orgCalls.Load(), globalFastCalls.Load(), before.RequestCount, after.RequestCount, before.ErrorCount, after.ErrorCount, before.LatencyEWMAMs, after.LatencyEWMAMs, before.CircuitState, after.CircuitState)
				}
				// Operator slow may be tried once; that failure opens its own breaker.
				slowCalls, slowHealth := globalSlowCalls.Load(), srv.handlers.healthMonitor.GetHealth("slow")
				if slowCalls > 1 || slowHealth.ErrorCount != slowCalls || (slowCalls == 1 && slowHealth.CircuitState != "open") {
					t.Fatalf("operator slow breaker: calls=%d (before org requests %d) errors=%d circuit=%s", slowCalls, slowBefore, slowHealth.ErrorCount, slowHealth.CircuitState)
				}
			})
		}
	}
}

// An explicit provider lock to an operator provider the org has no credentials
// for is refused for the org's byok key, before any call. A managed key's lock
// to it permits a model fallback on that same provider while the key has
// credits, and is refused before any call when it has none.
func TestLockedOperatorModelFallbackByKeyType(t *testing.T) {
	for _, stream := range []bool{false, true} {
		for _, breakerEnabled := range []bool{false, true} {
			t.Run(fmt.Sprintf("stream=%t/breaker=%t", stream, breakerEnabled), func(t *testing.T) {
				var primaryCalls, backupCalls atomic.Int64
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.URL.Path != "/v1/chat/completions" {
						w.WriteHeader(http.StatusNotFound)
						return
					}
					var request struct {
						Model  string `json:"model"`
						Stream bool   `json:"stream"`
					}
					if err := json.NewDecoder(r.Body).Decode(&request); err != nil {
						w.WriteHeader(http.StatusBadRequest)
						return
					}
					switch request.Model {
					case "primary-model":
						primaryCalls.Add(1)
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(http.StatusServiceUnavailable)
						io.WriteString(w, `{"error":{"message":"synthetic upstream unavailable","type":"server_error"}}`)
					case "backup-model":
						backupCalls.Add(1)
						if request.Stream {
							w.Header().Set("Content-Type", "text/event-stream")
							io.WriteString(w, "data: {\"id\":\"synthetic\",\"model\":\"backup-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"synthetic backup response\"}}]}\n\ndata: [DONE]\n\n")
							return
						}
						w.Header().Set("Content-Type", "application/json")
						io.WriteString(w, `{"id":"synthetic-completion","object":"chat.completion","model":"backup-model","choices":[{"index":0,"message":{"role":"assistant","content":"synthetic backup response"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
					default:
						w.WriteHeader(http.StatusBadRequest)
					}
				}))
				t.Cleanup(upstream.Close)

				cfg := config.DefaultConfig()
				cfg.Providers = map[string]config.ProviderConfig{
					"a": {BaseURL: upstream.URL, APIFormat: "openai", Models: []string{"primary-model", "backup-model"}},
				}
				cfg.Auth.Keys = []config.AuthKeyConfig{
					{Name: "synthetic-org", Key: "synthetic-org-probe", KeyType: "byok", Metadata: map[string]string{"org_id": "synthetic-org"}},
					{Name: "synthetic-managed", Key: "synthetic-managed-probe", KeyType: "managed", CreditBalance: 5, Metadata: map[string]string{"org_id": "synthetic-org"}},
					{Name: "synthetic-managed-empty", Key: "synthetic-managed-empty-probe", KeyType: "managed", Metadata: map[string]string{"org_id": "synthetic-org"}},
				}
				cfg.Routing = config.RoutingConfig{
					DefaultStrategy: "round-robin",
					Targets: map[string][]config.RoutingTargetConfig{
						"primary-model": {{Provider: "a"}},
					},
					ModelFallbacks: map[string][]string{"primary-model": {"backup-model"}},
					ProviderLock:   config.ProviderLockConfig{Enabled: true},
					Failover:       config.FailoverConfig{Enabled: true, MaxAttempts: 1},
					CircuitBreaker: config.CircuitBreakerConfig{Enabled: breakerEnabled, FailureThreshold: 3, Cooldown: time.Hour},
				}
				srv, gateway := creditedAdaptiveServer(t, cfg)
				store := tenant.NewStore()
				store.Set("synthetic-org", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{}})
				srv.handlers.tenantStore = store

				// Without a lock, the byok key cannot use operator credentials.
				status, body := adaptiveHTTP(t, gateway, "primary-model", "synthetic-org-probe", stream)
				if status != http.StatusForbidden || !strings.Contains(body, "not available for this API key") {
					t.Fatalf("unlocked response: status=%d body=%s", status, body)
				}
				if primaryCalls.Load() != 0 || backupCalls.Load() != 0 {
					t.Fatalf("unlocked upstream calls: primary=%d backup=%d", primaryCalls.Load(), backupCalls.Load())
				}

				// A lock does not give the byok key operator credentials either.
				status, body = adaptiveHTTP(t, gateway, "primary-model", "synthetic-org-probe", stream, http.Header{"X-Agentcc-Provider-Lock": {"a"}})
				if status != http.StatusForbidden || !strings.Contains(body, "provider_lock_not_allowed") {
					t.Fatalf("byok key locked response: status=%d body=%s", status, body)
				}
				if primaryCalls.Load() != 0 || backupCalls.Load() != 0 {
					t.Fatalf("byok key locked upstream calls: primary=%d backup=%d", primaryCalls.Load(), backupCalls.Load())
				}

				// A managed key without credits is refused before any call.
				status, body = adaptiveHTTP(t, gateway, "primary-model", "synthetic-managed-empty-probe", stream, http.Header{"X-Agentcc-Provider-Lock": {"a"}})
				if status != http.StatusPaymentRequired || !strings.Contains(body, "insufficient_credits") {
					t.Fatalf("managed key without credits: status=%d body=%s", status, body)
				}
				if primaryCalls.Load() != 0 || backupCalls.Load() != 0 {
					t.Fatalf("managed key without credits upstream calls: primary=%d backup=%d", primaryCalls.Load(), backupCalls.Load())
				}

				status, body, headers := adaptiveHTTPResponse(t, gateway, "primary-model", "synthetic-managed-probe", stream, http.Header{"X-Agentcc-Provider-Lock": {"a"}})
				if status != http.StatusOK || !strings.Contains(body, "synthetic backup response") || !strings.Contains(body, `"model":"backup-model"`) || (stream && !strings.Contains(body, "[DONE]")) {
					t.Fatalf("locked fallback response: status=%d primary_calls=%d backup_calls=%d body=%s", status, primaryCalls.Load(), backupCalls.Load(), body)
				}
				if got := headers.Get("x-agentcc-provider"); got != "a" {
					t.Fatalf("fallback provider=%q, want a", got)
				}
				if got := headers.Get("x-agentcc-provider-locked"); got != "a" {
					t.Fatalf("accepted provider lock=%q, want a", got)
				}
				if got := headers.Get("x-agentcc-fallback-used"); got != "true" {
					t.Fatalf("fallback used=%q, want true", got)
				}
				if primaryCalls.Load() != 1 || backupCalls.Load() != 1 {
					t.Fatalf("upstream calls: primary=%d backup=%d, want 1/1", primaryCalls.Load(), backupCalls.Load())
				}
				if breakerEnabled {
					health := srv.handlers.healthMonitor.GetHealth("a")
					if health.CircuitState != "closed" {
						t.Fatalf("breaker state=%s, want closed", health.CircuitState)
					}
				}
			})
		}
	}
}

// An operator outage changes shared router eligibility, not the org's own A.
// Keep B healthy and operator-only: a 200 by sending the request to B is wrong.
func TestOrgOnlyFailoverDuringOperatorOutage(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			primary, a := newKeyedUpstream(t, http.StatusServiceUnavailable, "synthetic-operator-a")
			backup, b := newKeyedUpstream(t, http.StatusServiceUnavailable)
			cfg := lockedFallbackConfig(a.URL, b.URL, true)
			cfg.Routing.Targets["primary-model"] = []config.RoutingTargetConfig{{Provider: "b"}, {Provider: "a"}}
			cfg.Routing.ModelFallbacks = nil
			cfg.Routing.CircuitBreaker.FailureThreshold = 1
			cfg.Auth.Keys = append(cfg.Auth.Keys, config.AuthKeyConfig{Name: "operator", Key: "synthetic-operator-probe", KeyType: "internal"})
			org := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
				"a": {Enabled: true, APIKey: "synthetic-org-a", Models: []string{"primary-model"}},
			}}
			srv, gw := lockedFallbackServer(t, cfg, org, cfg.Providers)
			status, _, _ := lockedFallbackRequest(t, gw, stream, "a", "", "synthetic-operator-probe")
			if status != http.StatusBadGateway || primary.count("synthetic-operator-a") != 1 {
				t.Fatalf("operator outage not established: status=%d calls=%d", status, primary.count("synthetic-operator-a"))
			}
			shared := srv.handlers.healthMonitor.GetHealth("a")
			if shared.Healthy || shared.CircuitState != "open" || shared.ErrorCount != 1 {
				t.Fatalf("operator A was not removed from shared routing: %+v", shared)
			}
			status, body, header := lockedFallbackRequest(t, gw, stream, "", "")
			if status != http.StatusOK || header.Get("x-agentcc-provider") != "a" || !strings.Contains(body, "synthetic response") || (stream && !strings.Contains(body, "[DONE]")) || primary.count("synthetic-org-a") != 1 {
				t.Fatalf("independent org A failed: status=%d provider=%s org_calls=%d body=%s", status, header.Get("x-agentcc-provider"), primary.count("synthetic-org-a"), body)
			}
			primary.mu.Lock()
			primary.failing["synthetic-org-a"] = true
			primary.mu.Unlock()
			status, _, _ = lockedFallbackRequest(t, gw, stream, "", "")
			if status != http.StatusBadGateway || primary.count("synthetic-org-a") != 2 {
				t.Fatalf("org outage not established: status=%d org_calls=%d", status, primary.count("synthetic-org-a"))
			}
			status, body, _ = lockedFallbackRequest(t, gw, stream, "", "")
			if status != http.StatusServiceUnavailable || !strings.Contains(body, "all_providers_unavailable") || primary.count("synthetic-org-a") != 2 {
				t.Fatalf("expected scoped refusal: status=%d org_calls=%d body=%s", status, primary.count("synthetic-org-a"), body)
			}
			// B's breaker is closed. The shared prefilter alone must prevent an
			// operator call to B when its router target is marked unhealthy.
			srv.registry.Router().SetHealthy("b", false)
			status, _, _ = lockedFallbackRequest(t, gw, stream, "", "", "synthetic-operator-probe")
			if status != http.StatusServiceUnavailable {
				t.Fatalf("operator bypassed shared health: %d", status)
			}
			if primary.count("synthetic-operator-a") != 1 || backup.count("synthetic-operator-b") != 0 {
				t.Fatalf("unexpected operator dispatch: A=%d B=%d", primary.count("synthetic-operator-a"), backup.count("synthetic-operator-b"))
			}
			after := srv.handlers.healthMonitor.GetHealth("a")
			if after.Healthy || after.CircuitState != "open" || after.ErrorCount != shared.ErrorCount || after.RequestCount != shared.RequestCount {
				t.Fatalf("org results changed shared health: before=%+v after=%+v", shared, after)
			}
		})
	}
}
