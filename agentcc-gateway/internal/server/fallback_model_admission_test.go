package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"

	budgettracker "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	rbacplugin "github.com/futureagi/agentcc-gateway/internal/plugins/rbac"
	rbacpkg "github.com/futureagi/agentcc-gateway/internal/rbac"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const fallbackAdmissionKey = "synthetic-internal"

// fallbackUpstream records the model of every request the fallback provider serves.
type fallbackUpstream struct {
	mu     sync.Mutex
	models []string
}

func (u *fallbackUpstream) served() []string {
	u.mu.Lock()
	defer u.mu.Unlock()
	return slices.Clone(u.models)
}

// newFallbackAdmissionServer serves "primary" from a provider that always
// fails and "fallback" and "allowed-fallback" from one that answers. The
// fallback chains are the org's own when orgChains is set, else the gateway's.
func newFallbackAdmissionServer(t *testing.T, stream, orgChains bool, chains map[string][]string, allowedModels []string) (*Server, *httptest.Server, *fallbackUpstream) {
	t.Helper()
	return newFallbackAdmissionServerWith(t, stream, orgChains, chains, allowedModels, nil)
}

// newFallbackAdmissionServerWith is newFallbackAdmissionServer with a hook
// that adjusts the gateway config before the server is built.
func newFallbackAdmissionServerWith(t *testing.T, stream, orgChains bool, chains map[string][]string, allowedModels []string, adjust func(*config.Config)) (*Server, *httptest.Server, *fallbackUpstream) {
	t.Helper()
	primary := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(http.StatusServiceUnavailable) }))
	t.Cleanup(primary.Close)
	up := &fallbackUpstream{}
	shared := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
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
		writeProbeResponse(w, stream, "fallback-served")
	}))
	t.Cleanup(shared.Close)

	cfg := probeConfig(primary.URL)
	cfg.Providers["shared"] = config.ProviderConfig{BaseURL: shared.URL, APIFormat: "openai", Models: []string{"fallback", "allowed-fallback"}}
	// A router makes the gateway's failover policy apply, so the primary's
	// 503 starts the fallback walk. No model has routing targets, so
	// "primary" is still called directly.
	cfg.Routing.DefaultStrategy = "round-robin"
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:     "synthetic",
		Key:      fallbackAdmissionKey,
		KeyType:  "internal",
		Models:   allowedModels,
		Metadata: map[string]string{"org_id": "fallback-org"},
	}}
	orgCfg := &tenant.OrgConfig{}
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
	return srv, gateway, up
}

// withRoleCheck runs the key and role checks, with a default role that holds
// every provider and only the given model permissions.
func withRoleCheck(srv *Server, modelPermissions ...string) {
	withRolePermissions(srv, append([]string{"providers:*"}, modelPermissions...)...)
}

// withRolePermissions runs the key and role checks, with a default role that
// holds exactly the given permissions.
func withRolePermissions(srv *Server, permissions ...string) {
	store := rbacpkg.NewStore(config.RBACConfig{
		Enabled:     true,
		DefaultRole: "restricted",
		Roles: map[string]config.RBACRoleConfig{
			"restricted": {Permissions: permissions},
		},
	})
	srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), rbacplugin.New(store, true))
}

// withBudgetCheck runs the key and budget checks against tracker.
func withBudgetCheck(srv *Server, tracker *budgettracker.Tracker, pricing *budgetplugin.PricingLookup) {
	srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), budgetplugin.New(tracker, pricing, true, nil))
}

// assertNoFallbackDetail fails when an error body tells the caller about a
// fallback model, the role that refused it, or its spend.
func assertNoFallbackDetail(t *testing.T, body string) {
	t.Helper()
	for _, detail := range []string{"fallback", "restricted", "RBAC", "budget", "$"} {
		if strings.Contains(body, detail) {
			t.Errorf("error body mentions %q: %s", detail, body)
		}
	}
}

func forEachFallbackSource(t *testing.T, run func(t *testing.T, stream, orgChains bool)) {
	for _, orgChains := range []bool{false, true} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("org_chains=%t/stream=%t", orgChains, stream), func(t *testing.T) {
				run(t, stream, orgChains)
			})
		}
	}
}

func TestModelFallbackSkipsModelsOutsideKeyModelList(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"primary": {"fallback", "allowed-fallback"}}
		_, gateway, up := newFallbackAdmissionServer(t, stream, orgChains, chains, []string{"primary", "allowed-fallback"})
		status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream)
		if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
			t.Fatalf("status=%d body=%s, want the allowed fallback's answer", status, body)
		}
		if got := up.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
			t.Fatalf("fallback provider served %v, want only the key's allowed model", got)
		}
	})
}

func TestModelFallbackWithoutAllowedModelKeepsPrimaryError(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"primary": {"fallback"}}
		_, gateway, up := newFallbackAdmissionServer(t, stream, orgChains, chains, []string{"primary"})
		if status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream); status == http.StatusOK {
			t.Fatalf("status=%d body=%s, want the primary failure", status, body)
		}
		if got := up.served(); len(got) != 0 {
			t.Fatalf("fallback provider served %v for a model the key may not use", got)
		}
	})
}

func TestModelFallbackSkipsModelsOutsideRolePermissions(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"primary": {"fallback", "allowed-fallback"}}
		srv, gateway, up := newFallbackAdmissionServer(t, stream, orgChains, chains, nil)
		withRoleCheck(srv, "models:primary", "models:allowed-fallback")
		status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream)
		if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
			t.Fatalf("status=%d body=%s, want the allowed fallback's answer", status, body)
		}
		if got := up.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
			t.Fatalf("fallback provider served %v, want only the role's permitted model", got)
		}
	})
}

// A requested model no provider serves is replaced while the provider is
// resolved, before the pipeline runs.
func TestResolvedModelFallbackRespectsKeyModelList(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"missing": {"fallback", "allowed-fallback"}}
		_, gateway, up := newFallbackAdmissionServer(t, stream, orgChains, chains, []string{"missing", "allowed-fallback"})
		status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
		if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
			t.Fatalf("status=%d body=%s, want the allowed fallback's answer", status, body)
		}
		if got := up.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
			t.Fatalf("fallback provider served %v, want only the key's allowed model", got)
		}
	})
}

func TestResolvedModelFallbackRespectsRolePermissions(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"missing": {"fallback"}}
		srv, gateway, up := newFallbackAdmissionServer(t, stream, orgChains, chains, nil)
		withRoleCheck(srv, "models:missing")
		// The caller is told the requested model was not found, as without
		// a fallback, not about the fallback the role does not hold.
		status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
		if status != http.StatusNotFound || !strings.Contains(body, "model_not_found") {
			t.Fatalf("status=%d body=%s, want the requested model's own 404", status, body)
		}
		assertNoFallbackDetail(t, body)
		if got := up.served(); len(got) != 0 {
			t.Fatalf("fallback provider served %v for a model the role does not hold", got)
		}

		srv, gateway, up = newFallbackAdmissionServer(t, stream, orgChains, chains, nil)
		withRoleCheck(srv, "models:missing", "models:fallback")
		status, body = probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
		if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
			t.Fatalf("status=%d body=%s, want the permitted fallback's answer", status, body)
		}
		if got := up.served(); !slices.Equal(got, []string{"fallback"}) {
			t.Fatalf("fallback provider served %v, want the permitted fallback model", got)
		}
	})
}

// A resolved fallback the role refuses gives way to a later one it permits.
func TestResolvedModelFallbackRefusedByRoleTriesLaterFallbacks(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"missing": {"fallback", "allowed-fallback"}}
		srv, gateway, up := newFallbackAdmissionServer(t, stream, orgChains, chains, nil)
		withRoleCheck(srv, "models:missing", "models:allowed-fallback")
		status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
		if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
			t.Fatalf("status=%d body=%s, want the permitted later fallback's answer", status, body)
		}
		if got := up.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
			t.Fatalf("fallback provider served %v, want only the role's permitted model", got)
		}

		// When the role permits none of them, the requested model's own error.
		srv, gateway, up = newFallbackAdmissionServer(t, stream, orgChains, chains, nil)
		withRoleCheck(srv, "models:missing")
		status, body = probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
		if status != http.StatusNotFound || !strings.Contains(body, "model_not_found") {
			t.Fatalf("status=%d body=%s, want the requested model's own 404", status, body)
		}
		assertNoFallbackDetail(t, body)
		if got := up.served(); len(got) != 0 {
			t.Fatalf("fallback provider served %v for models the role does not hold", got)
		}
	})
}

// A resolved fallback past its budget gives way to a later one within budget.
func TestResolvedModelFallbackOverBudgetTriesLaterFallbacks(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"missing": {"fallback", "allowed-fallback"}}
		srv, gateway, up := newFallbackAdmissionServer(t, stream, orgChains, chains, nil)
		tracker := budgettracker.NewTracker(config.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "monthly",
			Org:           &config.BudgetLevelConfig{Limit: 1000, PerModel: map[string]float64{"fallback": 1}},
		})
		tracker.RecordSpend("", "", "", "fallback", nil, 5)
		withBudgetCheck(srv, tracker, budgetplugin.NewPricingLookup(nil))
		status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
		if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
			t.Fatalf("status=%d body=%s, want the later fallback's answer", status, body)
		}
		if got := up.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
			t.Fatalf("fallback provider served %v, want only the fallback within budget", got)
		}

		// When every fallback is past its budget, the requested model's own error.
		srv, gateway, up = newFallbackAdmissionServer(t, stream, orgChains, chains, nil)
		tracker = budgettracker.NewTracker(config.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "monthly",
			Org:           &config.BudgetLevelConfig{Limit: 1000, PerModel: map[string]float64{"fallback": 1, "allowed-fallback": 1}},
		})
		tracker.RecordSpend("", "", "", "fallback", nil, 5)
		tracker.RecordSpend("", "", "", "allowed-fallback", nil, 5)
		withBudgetCheck(srv, tracker, budgetplugin.NewPricingLookup(nil))
		status, body = probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
		if status != http.StatusNotFound || !strings.Contains(body, "model_not_found") {
			t.Fatalf("status=%d body=%s, want the requested model's own 404", status, body)
		}
		assertNoFallbackDetail(t, body)
		if got := up.served(); len(got) != 0 {
			t.Fatalf("fallback provider served %v for models past their budget", got)
		}
	})
}

// Spend served by a fallback counts against the fallback's own per-model
// limit, which then refuses it.
func TestModelFallbackSpendReachesFallbackModelLimit(t *testing.T) {
	for _, orgChains := range []bool{false, true} {
		t.Run(fmt.Sprintf("org_chains=%t", orgChains), func(t *testing.T) {
			chains := map[string][]string{"primary": {"fallback"}}
			srv, gateway, up := newFallbackAdmissionServer(t, false, orgChains, chains, nil)
			tracker := budgettracker.NewTracker(config.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "monthly",
				Org:           &config.BudgetLevelConfig{Limit: 1000, PerModel: map[string]float64{"fallback": 2}},
			})
			// One dollar per answer, whichever name the answer is priced by:
			// each carries one prompt token.
			pricing := budgetplugin.NewPricingLookup(map[string]config.CustomPricing{
				"synthetic-model": {InputPerMTok: 1_000_000},
				"primary":         {InputPerMTok: 1_000_000},
				"fallback":        {InputPerMTok: 1_000_000},
			})
			withBudgetCheck(srv, tracker, pricing)
			for i := 0; i < 2; i++ {
				if status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, false); status != http.StatusOK {
					t.Fatalf("request %d: status=%d body=%s, want the fallback's answer", i+1, status, body)
				}
			}
			if status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, false); status == http.StatusOK {
				t.Fatalf("status=%d body=%s, want the fallback refused once its limit is spent", status, body)
			}
			if got := up.served(); len(got) != 2 {
				t.Fatalf("fallback provider served %v, want two answers before its limit", got)
			}
		})
	}
}

// A runtime fallback to another provider is held to the role's provider
// permissions.
func TestModelFallbackRespectsRoleProviderPermissions(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"primary": {"fallback"}}
		srv, gateway, up := newFallbackAdmissionServer(t, stream, orgChains, chains, nil)
		withRolePermissions(srv, "models:primary", "models:fallback", "providers:probe")
		if status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream); status == http.StatusOK {
			t.Fatalf("status=%d body=%s, want the primary failure", status, body)
		}
		if got := up.served(); len(got) != 0 {
			t.Fatalf("fallback provider served %v on a provider the role does not hold", got)
		}

		srv, gateway, up = newFallbackAdmissionServer(t, stream, orgChains, chains, nil)
		withRolePermissions(srv, "models:primary", "models:fallback", "providers:probe", "providers:shared")
		status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream)
		if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
			t.Fatalf("status=%d body=%s, want the permitted provider's answer", status, body)
		}
	})
}

// A runtime fallback to another provider is held to the key's provider list.
func TestModelFallbackRespectsKeyProviderList(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"primary": {"fallback"}}
		limitProviders := func(providers ...string) func(*config.Config) {
			return func(cfg *config.Config) { cfg.Auth.Keys[0].Providers = providers }
		}
		_, gateway, up := newFallbackAdmissionServerWith(t, stream, orgChains, chains, nil, limitProviders("probe"))
		if status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream); status == http.StatusOK {
			t.Fatalf("status=%d body=%s, want the primary failure", status, body)
		}
		if got := up.served(); len(got) != 0 {
			t.Fatalf("fallback provider served %v on a provider the key may not use", got)
		}

		// The same holds for a fallback chosen while the provider is resolved.
		resolved := map[string][]string{"missing": {"fallback"}}
		_, gateway, up = newFallbackAdmissionServerWith(t, stream, orgChains, resolved, nil, limitProviders("probe"))
		if status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream); status != http.StatusNotFound {
			t.Fatalf("status=%d body=%s, want the requested model's own 404", status, body)
		}
		if got := up.served(); len(got) != 0 {
			t.Fatalf("fallback provider served %v on a provider the key may not use", got)
		}

		_, gateway, up = newFallbackAdmissionServerWith(t, stream, orgChains, chains, nil, limitProviders("probe", "shared"))
		status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream)
		if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
			t.Fatalf("status=%d body=%s, want the listed provider's answer", status, body)
		}
		if got := up.served(); !slices.Equal(got, []string{"fallback"}) {
			t.Fatalf("fallback provider served %v, want the fallback model", got)
		}
	})
}
