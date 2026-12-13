package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	budgettracker "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	rbacplugin "github.com/futureagi/agentcc-gateway/internal/plugins/rbac"
	rbacpkg "github.com/futureagi/agentcc-gateway/internal/rbac"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// firstFallbackHost is the only provider serving "fallback", the first entry
// of the chain for "missing".
const firstFallbackHost = "other-host"

// newTwoHostFallbackServer serves "fallback" from firstFallbackHost and
// "allowed-fallback" from "shared". No provider serves "missing", whose chain
// is ["fallback", "allowed-fallback"]; the chain is the org's own when
// orgChains is set, else the gateway's. Each upstream answers with the model
// it was sent, and records it.
func newTwoHostFallbackServer(t *testing.T, stream, orgChains, cacheOn bool) (*Server, *httptest.Server, *fallbackUpstream, *fallbackUpstream) {
	t.Helper()
	return newTwoHostFallbackServerWithChain(t, stream, orgChains, cacheOn, []string{"fallback", "allowed-fallback"})
}

// fallbackRecordingUpstream answers with the model it was sent, and records it.
func fallbackRecordingUpstream(t *testing.T, stream bool) (*httptest.Server, *fallbackUpstream) {
	t.Helper()
	up := &fallbackUpstream{}
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			return
		}
		var body struct {
			Model string `json:"model"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		up.mu.Lock()
		up.models = append(up.models, body.Model)
		up.mu.Unlock()
		writeProbeResponse(w, stream, "served:"+body.Model)
	}))
	t.Cleanup(s.Close)
	return s, up
}

// newTwoHostFallbackServerWithChain is newTwoHostFallbackServer with chain as
// the fallback chain for "missing".
func newTwoHostFallbackServerWithChain(t *testing.T, stream, orgChains, cacheOn bool, chain []string) (*Server, *httptest.Server, *fallbackUpstream, *fallbackUpstream) {
	t.Helper()
	return newTwoHostFallbackServerWith(t, stream, orgChains, cacheOn, chain, nil)
}

// newTwoHostFallbackServerWith is newTwoHostFallbackServerWithChain with a
// hook that adjusts the gateway config before the server is built.
func newTwoHostFallbackServerWith(t *testing.T, stream, orgChains, cacheOn bool, chain []string, adjust func(*config.Config)) (*Server, *httptest.Server, *fallbackUpstream, *fallbackUpstream) {
	t.Helper()
	firstServer, first := fallbackRecordingUpstream(t, stream)
	sharedServer, shared := fallbackRecordingUpstream(t, stream)
	primary := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(http.StatusServiceUnavailable) }))
	t.Cleanup(primary.Close)

	cfg := probeConfig(primary.URL)
	cfg.Providers[firstFallbackHost] = config.ProviderConfig{BaseURL: firstServer.URL, APIFormat: "openai", Models: []string{"fallback"}}
	cfg.Providers["shared"] = config.ProviderConfig{BaseURL: sharedServer.URL, APIFormat: "openai", Models: []string{"allowed-fallback"}}
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:     "synthetic",
		Key:      fallbackAdmissionKey,
		KeyType:  "internal",
		Metadata: map[string]string{"org_id": "fallback-org"},
	}}
	chains := map[string][]string{"missing": chain}
	orgCfg := &tenant.OrgConfig{}
	if cacheOn {
		orgCfg.Cache = &tenant.CacheConfig{Enabled: true}
	}
	if orgChains {
		orgCfg.Routing = &tenant.RoutingConfig{ModelFallbacks: chains}
	} else {
		cfg.Routing.ModelFallbacks = chains
	}
	if adjust != nil {
		adjust(cfg)
	}
	tenants := tenant.NewStore()
	tenants.Set("fallback-org", orgCfg)
	srv, gateway := newProbeServer(t, cfg, tenants)
	return srv, gateway, first, shared
}

// fallbackRoleStore has a default role holding exactly the given permissions.
func fallbackRoleStore(permissions ...string) *rbacpkg.Store {
	return rbacpkg.NewStore(config.RBACConfig{
		Enabled:     true,
		DefaultRole: "restricted",
		Roles: map[string]config.RBACRoleConfig{
			"restricted": {Permissions: permissions},
		},
	})
}

// fallbackCacheRequest sends a non-streamed chat request for model and
// returns the status, headers and body.
func fallbackCacheRequest(t *testing.T, gateway *httptest.Server, model string) (int, http.Header, string) {
	t.Helper()
	req, err := http.NewRequest(http.MethodPost, gateway.URL+"/v1/chat/completions",
		strings.NewReader(fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":"probe"}]}`, model)))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+fallbackAdmissionKey)
	resp, err := (&http.Client{Timeout: 3 * time.Second}).Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatal(err)
	}
	return resp.StatusCode, resp.Header, string(body)
}

// A fallback resolved before the pipeline ran, on a provider the role does
// not hold, gives way to a later fallback on a provider it holds.
func TestResolvedFallbackProviderRefusedByRoleTriesLaterFallbacks(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		srv, gateway, first, shared := newTwoHostFallbackServer(t, stream, orgChains, false)
		withRolePermissions(srv, "models:missing", "models:fallback", "models:allowed-fallback", "providers:shared")
		status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
		if status != http.StatusOK || !strings.Contains(body, "served:allowed-fallback") {
			t.Fatalf("status=%d body=%s, want the later fallback's answer", status, body)
		}
		if got := first.served(); len(got) != 0 {
			t.Fatalf("provider the role does not hold served %v", got)
		}
		if got := shared.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
			t.Fatalf("permitted provider served %v, want the later fallback", got)
		}

		// When the role holds none of the fallbacks' providers, the requested
		// model's own error, naming neither the role nor a provider.
		srv, gateway, first, shared = newTwoHostFallbackServer(t, stream, orgChains, false)
		withRolePermissions(srv, "models:missing", "models:fallback", "models:allowed-fallback", "providers:probe")
		status, body = probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
		if status != http.StatusNotFound || !strings.Contains(body, "model_not_found") {
			t.Fatalf("status=%d body=%s, want the requested model's own 404", status, body)
		}
		assertNoFallbackDetail(t, body)
		for _, detail := range []string{firstFallbackHost, "shared"} {
			if strings.Contains(body, detail) {
				t.Errorf("error body names provider %q: %s", detail, body)
			}
		}
		if got := append(first.served(), shared.served()...); len(got) != 0 {
			t.Fatalf("providers the role does not hold served %v", got)
		}
	})
}

// A fallback the role refuses neither answers from its cache entry nor stores
// another model's answer under it, and a later cache hit reports neither its
// provider nor a fallback.
func TestRefusedResolvedFallbackSkipsItsCacheEntry(t *testing.T) {
	for _, orgChains := range []bool{false, true} {
		t.Run(fmt.Sprintf("org_chains=%t", orgChains), func(t *testing.T) {
			srv, gateway, first, shared := newTwoHostFallbackServer(t, false, orgChains, true)
			responses := cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute)
			withCachedRole := func(permissions ...string) {
				srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), rbacplugin.New(fallbackRoleStore(permissions...), true), responses)
			}

			// A role that holds "fallback" asks for it; its answer is cached.
			withCachedRole("models:fallback", "providers:*")
			if status, _, body := fallbackCacheRequest(t, gateway, "fallback"); status != http.StatusOK || !strings.Contains(body, "served:fallback") {
				t.Fatalf("status=%d body=%s, want the fallback model's answer", status, body)
			}

			// A role that does not hold it gets the later fallback's live answer.
			withCachedRole("models:missing", "models:allowed-fallback", "providers:*")
			status, _, body := fallbackCacheRequest(t, gateway, "missing")
			if status != http.StatusOK || !strings.Contains(body, "served:allowed-fallback") {
				t.Fatalf("status=%d body=%s, want the permitted later fallback's live answer", status, body)
			}
			if got := shared.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
				t.Fatalf("later fallback's provider served %v, want one live call", got)
			}

			// The repeat is a cache hit for the requested model.
			status, headers, body := fallbackCacheRequest(t, gateway, "missing")
			if status != http.StatusOK || !strings.Contains(body, "served:allowed-fallback") || !strings.HasPrefix(headers.Get("x-agentcc-cache"), "hit") {
				t.Fatalf("status=%d cache=%q body=%s, want the stored answer from the cache", status, headers.Get("x-agentcc-cache"), body)
			}
			if got := headers.Get("x-agentcc-provider"); got == firstFallbackHost {
				t.Errorf("x-agentcc-provider = %q, the refused fallback's provider", got)
			}
			if got := headers.Get("x-agentcc-fallback-used"); got != "" {
				t.Errorf("x-agentcc-fallback-used = %q on a cache hit", got)
			}

			// The fallback model's own entry was neither served nor replaced.
			withCachedRole("models:fallback", "providers:*")
			if status, _, body := fallbackCacheRequest(t, gateway, "fallback"); status != http.StatusOK || !strings.Contains(body, "served:fallback") {
				t.Fatalf("status=%d body=%s, want the fallback model's own cached answer", status, body)
			}
			if got := first.served(); !slices.Equal(got, []string{"fallback"}) {
				t.Fatalf("fallback model's provider served %v, want only the first request", got)
			}
		})
	}
}

// A chain that names the resolved fallback again after a later entry does not
// bring back the provider the role refused for it, when that later entry is
// refused too.
func TestRepeatedResolvedFallbackKeepsProviderRefusal(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chain := []string{"fallback", "allowed-fallback", "fallback"}
		srv, gateway, first, shared := newTwoHostFallbackServerWithChain(t, stream, orgChains, false, chain)
		tracker := budgettracker.NewTracker(config.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "monthly",
			Org:           &config.BudgetLevelConfig{Limit: 1000, PerModel: map[string]float64{"allowed-fallback": 1}},
		})
		tracker.RecordSpend("", "", "", "allowed-fallback", nil, 5)
		roles := fallbackRoleStore("models:missing", "models:fallback", "models:allowed-fallback", "providers:shared", "providers:probe")
		srv.handlers.engine = pipeline.NewEngine(
			authplugin.New(srv.keyStore, true),
			rbacplugin.New(roles, true),
			budgetplugin.New(tracker, budgetplugin.NewPricingLookup(nil), true, nil),
		)

		status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
		if got := first.served(); len(got) != 0 {
			t.Fatalf("provider the role does not hold served %v", got)
		}
		if got := shared.served(); len(got) != 0 {
			t.Fatalf("fallback past its budget served %v", got)
		}
		if status != http.StatusNotFound || !strings.Contains(body, "model_not_found") {
			t.Fatalf("status=%d body=%s, want the requested model's own 404", status, body)
		}
		assertNoFallbackDetail(t, body)
	})
}

// firstCallProviderRefusal refuses provider at its first provider check in a
// request only, so a later check of the same provider would admit it.
type firstCallProviderRefusal struct {
	provider string
	mu       sync.Mutex
	checked  bool
}

func (p *firstCallProviderRefusal) Name() string  { return "first-call-provider-refusal" }
func (p *firstCallProviderRefusal) Priority() int { return 30 }
func (p *firstCallProviderRefusal) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *firstCallProviderRefusal) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *firstCallProviderRefusal) AdmitProvider(_ context.Context, _ *models.RequestContext, provider string) *models.APIError {
	if provider != p.provider {
		return nil
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.checked {
		return nil
	}
	p.checked = true
	return models.ErrForbidden("provider not admitted")
}

// Once the pipeline refused the provider resolved for a fallback, the handler
// does not call that provider for any fallback in the same request.
func TestRefusedResolvedFallbackProviderIsNotCalledLater(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		srv, gateway, first, shared := newTwoHostFallbackServer(t, stream, orgChains, false)
		srv.handlers.engine = pipeline.NewEngine(
			authplugin.New(srv.keyStore, true),
			&firstCallProviderRefusal{provider: firstFallbackHost},
		)

		status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
		if got := first.served(); len(got) != 0 {
			t.Fatalf("provider refused earlier in the request served %v", got)
		}
		if status != http.StatusOK || !strings.Contains(body, "served:allowed-fallback") {
			t.Fatalf("status=%d body=%s, want the later fallback's answer", status, body)
		}
		if got := shared.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
			t.Fatalf("permitted provider served %v, want the later fallback", got)
		}
	})
}

// A refused fallback's provider is not called for another fallback model it
// also serves, not only when the same model is tried again.
func TestRefusedResolvedFallbackProviderIsNotCalledForAnotherModel(t *testing.T) {
	chain := []string{"fallback", "alt-fallback", "allowed-fallback"}
	alsoServesAlt := func(cfg *config.Config) {
		first := cfg.Providers[firstFallbackHost]
		first.Models = []string{"fallback", "alt-fallback"}
		cfg.Providers[firstFallbackHost] = first
	}
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		for _, routed := range []bool{false, true} {
			t.Run(fmt.Sprintf("failover_targets=%t", routed), func(t *testing.T) {
				var srv *Server
				var gateway *httptest.Server
				var first, shared, routedUp *fallbackUpstream
				if routed {
					srv, gateway, first, shared, routedUp = newRoutedFallbackServer(t, stream, orgChains, chain, alsoServesAlt)
				} else {
					srv, gateway, first, shared = newTwoHostFallbackServerWith(t, stream, orgChains, false, chain, alsoServesAlt)
				}
				// The first fallback is past its budget, so when the later
				// fallbacks are walked only "alt-fallback", another model,
				// could still reach the refused provider.
				tracker := budgettracker.NewTracker(config.BudgetsConfig{
					Enabled:       true,
					DefaultPeriod: "monthly",
					Org:           &config.BudgetLevelConfig{Limit: 1000, PerModel: map[string]float64{"fallback": 1}},
				})
				tracker.RecordSpend("", "", "", "fallback", nil, 5)
				plugins := []pipeline.Plugin{
					&firstCallProviderRefusal{provider: firstFallbackHost},
					budgetplugin.New(tracker, budgetplugin.NewPricingLookup(nil), true, nil),
				}
				if routed {
					withRecoveringTargets(srv, plugins...)
				} else {
					srv.handlers.engine = pipeline.NewEngine(append([]pipeline.Plugin{authplugin.New(srv.keyStore, true)}, plugins...)...)
				}

				status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
				if got := first.served(); len(got) != 0 {
					t.Fatalf("provider refused earlier in the request served %v", got)
				}
				if routedUp != nil {
					if got := routedUp.served(); len(got) != 0 {
						t.Fatalf("requested model's routing targets served %v after the fallback was refused", got)
					}
				}
				if status != http.StatusOK || !strings.Contains(body, "served:allowed-fallback") {
					t.Fatalf("status=%d body=%s, want the last fallback's answer", status, body)
				}
				if got := shared.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
					t.Fatalf("permitted provider served %v, want the last fallback", got)
				}
			})
		}
	})
}

// routedHost serves only the routing targets of "missing".
const routedHost = "routed"

// newRoutedFallbackServer is newTwoHostFallbackServerWith with two routing
// targets for "missing" on routedHost, so the handler takes its failover path
// for that model, stream or not. The targets are unavailable when the
// provider is resolved, so "missing" still resolves to its first fallback;
// withRecoveringTargets makes them available again once the pipeline runs.
// routed records each model routedHost is sent.
func newRoutedFallbackServer(t *testing.T, stream, orgChains bool, chain []string, adjust func(*config.Config)) (srv *Server, gateway *httptest.Server, first, shared, routed *fallbackUpstream) {
	t.Helper()
	routedServer, routed := fallbackRecordingUpstream(t, stream)
	srv, gateway, first, shared = newTwoHostFallbackServerWith(t, stream, orgChains, false, chain, func(cfg *config.Config) {
		cfg.Providers[routedHost] = config.ProviderConfig{BaseURL: routedServer.URL, APIFormat: "openai", Models: []string{"routed-model"}}
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
			"missing": {{Provider: routedHost}, {Provider: routedHost, ModelOverride: "routed-model"}},
		}
		if adjust != nil {
			adjust(cfg)
		}
	})
	router := srv.handlers.registry.Router()
	if router == nil || !router.HasTargets("missing") {
		t.Fatal("requested model has no routing targets")
	}
	if fo := srv.handlers.effectiveFailover(nil); fo == nil || !fo.IsEnabled() {
		t.Fatal("failover is not enabled")
	}
	router.SetHealthy(routedHost, false)
	return srv, gateway, first, shared, routed
}

// targetRecovery marks a provider's routing targets available when the
// pipeline runs, after the requested model's provider was resolved.
type targetRecovery struct {
	router   *routing.Router
	provider string
}

func (p *targetRecovery) Name() string  { return "target-recovery" }
func (p *targetRecovery) Priority() int { return 90 }
func (p *targetRecovery) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	p.router.SetHealthy(p.provider, true)
	return pipeline.ResultContinue()
}
func (p *targetRecovery) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// withRecoveringTargets runs the key check and plugins, then makes
// routedHost's routing targets available.
func withRecoveringTargets(srv *Server, plugins ...pipeline.Plugin) {
	all := append([]pipeline.Plugin{authplugin.New(srv.keyStore, true)}, plugins...)
	all = append(all, &targetRecovery{router: srv.handlers.registry.Router(), provider: routedHost})
	srv.handlers.engine = pipeline.NewEngine(all...)
}

// With failover enabled for the requested model, a fallback refused by the
// pipeline gives way only to the later fallbacks still admitted; the requested
// model's routing targets are not tried with the refused fallback's model
// name, stream or not.
func TestRefusedResolvedFallbackOnFailoverPathTriesOnlyLaterFallbacks(t *testing.T) {
	twoFallbacks := []string{"fallback", "allowed-fallback"}
	routedRole := func(permissions ...string) pipeline.Plugin {
		return rbacplugin.New(fallbackRoleStore(append(permissions, "providers:"+routedHost)...), true)
	}
	assertNotServed := func(t *testing.T, first, routed *fallbackUpstream) {
		t.Helper()
		if got := first.served(); len(got) != 0 {
			t.Fatalf("refused fallback's provider served %v", got)
		}
		if got := routed.served(); len(got) != 0 {
			t.Fatalf("requested model's routing targets served %v after the fallback was refused", got)
		}
	}
	assertRequestedModelError := func(t *testing.T, status int, body string) {
		t.Helper()
		if status != http.StatusServiceUnavailable {
			t.Fatalf("status=%d body=%s, want the requested model's own 503", status, body)
		}
		assertNoFallbackDetail(t, body)
		for _, detail := range []string{firstFallbackHost, "shared", routedHost} {
			if strings.Contains(body, detail) {
				t.Errorf("error body names provider %q: %s", detail, body)
			}
		}
	}

	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		t.Run("role refuses first fallback provider", func(t *testing.T) {
			srv, gateway, first, shared, routed := newRoutedFallbackServer(t, stream, orgChains, twoFallbacks, nil)
			withRecoveringTargets(srv, routedRole("models:missing", "models:fallback", "models:allowed-fallback", "providers:shared"))
			status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
			assertNotServed(t, first, routed)
			if status != http.StatusOK || !strings.Contains(body, "served:allowed-fallback") {
				t.Fatalf("status=%d body=%s, want the later fallback's answer", status, body)
			}
			if got := shared.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
				t.Fatalf("permitted provider served %v, want the later fallback", got)
			}
		})

		t.Run("role holds no fallback provider", func(t *testing.T) {
			srv, gateway, first, shared, routed := newRoutedFallbackServer(t, stream, orgChains, twoFallbacks, nil)
			withRecoveringTargets(srv, routedRole("models:missing", "models:fallback", "models:allowed-fallback", "providers:probe"))
			status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
			assertNotServed(t, first, routed)
			if got := shared.served(); len(got) != 0 {
				t.Fatalf("provider the role does not hold served %v", got)
			}
			assertRequestedModelError(t, status, body)
		})

		t.Run("chain repeats refused fallback", func(t *testing.T) {
			chain := []string{"fallback", "allowed-fallback", "fallback"}
			srv, gateway, first, shared, routed := newRoutedFallbackServer(t, stream, orgChains, chain, nil)
			tracker := budgettracker.NewTracker(config.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "monthly",
				Org:           &config.BudgetLevelConfig{Limit: 1000, PerModel: map[string]float64{"allowed-fallback": 1}},
			})
			tracker.RecordSpend("", "", "", "allowed-fallback", nil, 5)
			withRecoveringTargets(srv,
				routedRole("models:missing", "models:fallback", "models:allowed-fallback", "providers:shared", "providers:probe"),
				budgetplugin.New(tracker, budgetplugin.NewPricingLookup(nil), true, nil),
			)
			status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
			assertNotServed(t, first, routed)
			if got := shared.served(); len(got) != 0 {
				t.Fatalf("fallback past its budget served %v", got)
			}
			assertRequestedModelError(t, status, body)
		})

		// The repeated entry passes the pipeline's second provider check, so
		// the request reaches the handler with the refused fallback's model
		// bound again.
		t.Run("chain repeats fallback whose provider was refused at first check", func(t *testing.T) {
			chain := []string{"fallback", "allowed-fallback", "fallback"}
			srv, gateway, first, shared, routed := newRoutedFallbackServer(t, stream, orgChains, chain, nil)
			tracker := budgettracker.NewTracker(config.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "monthly",
				Org:           &config.BudgetLevelConfig{Limit: 1000, PerModel: map[string]float64{"allowed-fallback": 1}},
			})
			tracker.RecordSpend("", "", "", "allowed-fallback", nil, 5)
			withRecoveringTargets(srv,
				&firstCallProviderRefusal{provider: firstFallbackHost},
				budgetplugin.New(tracker, budgetplugin.NewPricingLookup(nil), true, nil),
			)
			status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
			assertNotServed(t, first, routed)
			if got := shared.served(); len(got) != 0 {
				t.Fatalf("fallback past its budget served %v", got)
			}
			assertRequestedModelError(t, status, body)
		})

		t.Run("provider refused at first check only", func(t *testing.T) {
			srv, gateway, first, shared, routed := newRoutedFallbackServer(t, stream, orgChains, twoFallbacks, nil)
			withRecoveringTargets(srv, &firstCallProviderRefusal{provider: firstFallbackHost})
			status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
			assertNotServed(t, first, routed)
			if status != http.StatusOK || !strings.Contains(body, "served:allowed-fallback") {
				t.Fatalf("status=%d body=%s, want the later fallback's answer", status, body)
			}
			if got := shared.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
				t.Fatalf("permitted provider served %v, want the later fallback", got)
			}
		})
	})
}

func TestResolvedFallbackRefusedFollowsUnboundRecord(t *testing.T) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.FallbackModel = "fallback"
	if resolvedFallbackRefused(rc, "fallback") {
		t.Fatal("bound fallback still in place reported as refused")
	}
	// A later candidate naming the bound model again does not restore it.
	rc.FallbackUnbound = true
	if !resolvedFallbackRefused(rc, "fallback") {
		t.Fatal("bound fallback replaced by a repeated entry of the same model not reported as refused")
	}
	if resolvedFallbackRefused(rc, "") {
		t.Fatal("request without a bound fallback reported as refused")
	}
}
