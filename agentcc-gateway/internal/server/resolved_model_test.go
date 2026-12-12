package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	loggingplugin "github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	rbacplugin "github.com/futureagi/agentcc-gateway/internal/plugins/rbac"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	rbacpkg "github.com/futureagi/agentcc-gateway/internal/rbac"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// OME-1005: a routing override (routing.targets[OLD].model_override or a
// conditional route's model_override) dispatches the request as NEW. Every
// model-scoped policy must hold for the model dispatched as well as for the
// model the caller named, so an alias can never widen access: RBAC role
// permissions and team allow-lists, a key's allowed_models, access groups
// and per-model budgets. Spend is booked under the model dispatched, and the
// request keeps the name the caller asked for.

type ome1005Setup struct {
	keys   []config.AuthKeyConfig
	rbac   *config.RBACConfig
	budget *config.BudgetsConfig
	groups config.AccessGroupsConfig
	extra  []pipeline.Plugin
}

type ome1005Gateway struct {
	srv     *Server
	up      *okHost
	tracker *budgetpkg.Tracker
	probe   *okLogProbe
}

func newOME1005Gateway(t *testing.T, route func(*config.RoutingConfig), s ome1005Setup) *ome1005Gateway {
	t.Helper()
	g := &ome1005Gateway{probe: &okLogProbe{}}
	extra := append([]pipeline.Plugin{g.probe}, s.extra...)
	if s.rbac != nil {
		extra = append(extra, rbacplugin.New(rbacpkg.NewStore(*s.rbac), true))
	}
	if s.budget != nil {
		g.tracker = budgetpkg.NewTracker(*s.budget)
		extra = append(extra, budgetplugin.New(g.tracker, budgetplugin.NewPricingLookup(nil), true, nil))
	}
	g.srv, g.up = newBedrockAliasGateway(t, route, func(c *config.Config) {
		if len(s.keys) > 0 {
			c.Auth.Enabled = true
			c.Auth.Keys = s.keys
		}
		if s.groups != nil {
			c.Routing.AccessGroups = s.groups
		}
	}, extra...)
	return g
}

func ome1005Key(name string, meta map[string]string, allowedModels ...string) config.AuthKeyConfig {
	return config.AuthKeyConfig{Name: name, Key: "fixture-" + name, Owner: "fixture-owner", KeyType: "internal", Metadata: meta, Models: allowedModels}
}

// expect sends model with key and checks the answer. A refusal must not
// reach the upstream; an answer must reach it exactly once.
func (g *ome1005Gateway) expect(t *testing.T, key, model string, status int, code string) *httptest.ResponseRecorder {
	t.Helper()
	before, _ := g.up.calls()
	w := bedrockAliasChat(g.srv, key, model)
	after, _ := g.up.calls()
	if w.Code != status || (code != "" && r7Code(w) != code) {
		t.Errorf("key %q requesting %q: status %d code %q, want %d %q: %s", key, model, w.Code, r7Code(w), status, code, w.Body)
	}
	wantCalls := 0
	if status == http.StatusOK {
		wantCalls = 1
	}
	if got := len(after) - len(before); got != wantCalls {
		t.Errorf("key %q requesting %q made %d upstream calls, want %d", key, model, got, wantCalls)
	}
	return w
}

type ome1005Case struct {
	name, key, model string
	status           int
	code             string
}

func runOME1005Cases(t *testing.T, g *ome1005Gateway, cases []ome1005Case) {
	t.Helper()
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			w := g.expect(t, "fixture-"+c.key, c.model, c.status, c.code)
			if c.status == http.StatusOK {
				if got := w.Header().Get("x-agentcc-model-used"); got != bedrockAliasARN {
					t.Errorf("model used = %q, want the resolved %q", got, bedrockAliasARN)
				}
			}
		})
	}
}

// TestOME1005RBACResolvedModel pins RBAC role permissions and team model
// allow-lists on both the requested and the resolved model.
func TestOME1005RBACResolvedModel(t *testing.T) {
	anyProvider := "providers:*"
	rbacCfg := &config.RBACConfig{
		Enabled:     true,
		DefaultRole: "nobody",
		Roles: map[string]config.RBACRoleConfig{
			"old-only": {Permissions: []string{"models:" + bedrockAliasOld, anyProvider}},
			"new-only": {Permissions: []string{"models:" + bedrockAliasNew, anyProvider}},
			"both":     {Permissions: []string{"models:" + bedrockAliasOld, "models:" + bedrockAliasNew, anyProvider}},
			"member":   {Permissions: []string{"models:*", anyProvider}},
		},
		Teams: map[string]config.RBACTeamConfig{
			"team-old":  {Role: "member", Models: []string{bedrockAliasOld}},
			"team-new":  {Role: "member", Models: []string{bedrockAliasNew}},
			"team-both": {Role: "member", Models: []string{bedrockAliasOld, bedrockAliasNew}},
		},
	}
	keys := []config.AuthKeyConfig{
		ome1005Key("role-old", map[string]string{"role": "old-only"}),
		ome1005Key("role-new", map[string]string{"role": "new-only"}),
		ome1005Key("role-both", map[string]string{"role": "both"}),
		ome1005Key("team-old", map[string]string{"team": "team-old"}),
		ome1005Key("team-new", map[string]string{"team": "team-new"}),
		ome1005Key("team-both", map[string]string{"team": "team-both"}),
	}
	const denied = "permission_denied" // the code of a direct denial (models.ErrForbidden)
	for _, mechanism := range bedrockAliasMechanisms {
		t.Run(mechanism.name, func(t *testing.T) {
			g := newOME1005Gateway(t, mechanism.configure, ome1005Setup{keys: keys, rbac: rbacCfg})
			runOME1005Cases(t, g, []ome1005Case{
				// (iv) direct requests, unchanged: the shape of a direct denial.
				{"role_old_direct_new_denied", "role-old", bedrockAliasNew, http.StatusForbidden, denied},
				{"role_new_direct_new_allowed", "role-new", bedrockAliasNew, http.StatusOK, ""},
				{"role_both_direct_new_allowed", "role-both", bedrockAliasNew, http.StatusOK, ""},
				{"team_old_direct_new_denied", "team-old", bedrockAliasNew, http.StatusForbidden, denied},
				{"team_new_direct_new_allowed", "team-new", bedrockAliasNew, http.StatusOK, ""},
				// (i) allowed only OLD, OLD resolves to NEW: refused as NEW is.
				{"role_old_alias_refused", "role-old", bedrockAliasOld, http.StatusForbidden, denied},
				{"team_old_alias_refused", "team-old", bedrockAliasOld, http.StatusForbidden, denied},
				// (iii) allowed only NEW, requesting OLD: both names must be
				// allowed, so the alias is refused too.
				{"role_new_alias_refused", "role-new", bedrockAliasOld, http.StatusForbidden, denied},
				{"team_new_alias_refused", "team-new", bedrockAliasOld, http.StatusForbidden, denied},
				// (v) allowed both: the alias is served as NEW.
				{"role_both_alias_allowed", "role-both", bedrockAliasOld, http.StatusOK, ""},
				{"team_both_alias_allowed", "team-both", bedrockAliasOld, http.StatusOK, ""},
			})
		})
	}
}

// TestOME1005KeyACLResolvedModel pins a key's allowed_models and its access
// groups on both names. The old-name-only access group is
// TestBedrockOldModelAliasPolicy/access_group.
func TestOME1005KeyACLResolvedModel(t *testing.T) {
	keys := []config.AuthKeyConfig{
		ome1005Key("models-old", nil, bedrockAliasOld),
		ome1005Key("models-new", nil, bedrockAliasNew),
		ome1005Key("models-both", nil, bedrockAliasOld, bedrockAliasNew),
		ome1005Key("group-new", map[string]string{"access_groups": "new-only"}),
		ome1005Key("group-both", map[string]string{"access_groups": "both"}),
	}
	groups := config.AccessGroupsConfig{
		"new-only": {Models: []string{bedrockAliasNew}},
		"both":     {Models: []string{bedrockAliasOld, bedrockAliasNew}},
	}
	for _, mechanism := range bedrockAliasMechanisms {
		t.Run(mechanism.name, func(t *testing.T) {
			g := newOME1005Gateway(t, mechanism.configure, ome1005Setup{keys: keys, groups: groups})
			// The direct denial of NEW to an OLD-only key fixes the shape
			// an alias refusal must have.
			direct := g.expect(t, "fixture-models-old", bedrockAliasNew, http.StatusForbidden, "")
			runOME1005Cases(t, g, []ome1005Case{
				{"models_new_direct_allowed", "models-new", bedrockAliasNew, http.StatusOK, ""},
				{"group_new_direct_allowed", "group-new", bedrockAliasNew, http.StatusOK, ""},
				{"models_old_alias_refused", "models-old", bedrockAliasOld, http.StatusForbidden, r7Code(direct)},
				{"models_new_alias_refused", "models-new", bedrockAliasOld, http.StatusForbidden, r7Code(direct)},
				{"group_new_alias_refused", "group-new", bedrockAliasOld, http.StatusForbidden, "permission_denied"},
				{"models_both_alias_allowed", "models-both", bedrockAliasOld, http.StatusOK, ""},
				{"group_both_alias_allowed", "group-both", bedrockAliasOld, http.StatusOK, ""},
			})
		})
	}
}

// TestOME1005PerModelBudgetResolvedModel pins the per-model budget scope at
// the key and team levels: the cap of the model dispatched applies through
// the alias, spend is booked under that model, and the name the caller
// asked for is kept on the request.
func TestOME1005PerModelBudgetResolvedModel(t *testing.T) {
	const keyName, team = "budget-key", "budget-team"
	keys := []config.AuthKeyConfig{ome1005Key(keyName, map[string]string{"team": team})}
	levels := []struct {
		level, key string
		cfg        func(map[string]float64) config.BudgetsConfig
	}{
		{"key", keyName, func(pm map[string]float64) config.BudgetsConfig {
			return config.BudgetsConfig{Enabled: true, DefaultPeriod: "total",
				Keys: map[string]config.BudgetLevelConfig{keyName: {Limit: 1, PerModel: pm}}}
		}},
		{"team", team, func(pm map[string]float64) config.BudgetsConfig {
			return config.BudgetsConfig{Enabled: true, DefaultPeriod: "total",
				Teams: map[string]config.BudgetLevelConfig{team: {Limit: 1, PerModel: pm}}}
		}},
	}
	key := "fixture-" + keyName
	for _, mechanism := range bedrockAliasMechanisms {
		for _, lv := range levels {
			t.Run(mechanism.name+"/"+lv.level, func(t *testing.T) {
				// (ii) and (v): NEW's cap, reached through OLD.
				t.Run("resolved_cap_via_alias", func(t *testing.T) {
					cfg := lv.cfg(map[string]float64{bedrockAliasNew: 0.004})
					g := newOME1005Gateway(t, mechanism.configure, ome1005Setup{keys: keys, budget: &cfg})
					g.expect(t, key, bedrockAliasOld, http.StatusOK, "")
					g.probe.mu.Lock()
					requested := g.probe.model
					g.probe.mu.Unlock()
					if requested != bedrockAliasOld {
						t.Errorf("request model after the call = %q, want the requested %q kept for audit", requested, bedrockAliasOld)
					}
					_, perModel := g.tracker.GetSpend(lv.level, lv.key)
					if len(perModel) != 1 || models.SpendMicros(perModel[bedrockAliasNew]) != models.SpendMicros(bedrockAliasCostUSD) {
						t.Errorf("%s per-model spend = %v, want $%.6f under the resolved model only", lv.level, perModel, bedrockAliasCostUSD)
					}
					// NEW's $0.004 cap is spent: neither name may reach it.
					g.expect(t, key, bedrockAliasOld, http.StatusTooManyRequests, "budget_exceeded")
					g.expect(t, key, bedrockAliasNew, http.StatusTooManyRequests, "budget_exceeded")
				})
				// (iv) a direct request is held to its own cap, as before.
				t.Run("direct_cap_unchanged", func(t *testing.T) {
					cfg := lv.cfg(map[string]float64{bedrockAliasNew: 0.004})
					g := newOME1005Gateway(t, mechanism.configure, ome1005Setup{keys: keys, budget: &cfg})
					g.expect(t, key, bedrockAliasNew, http.StatusOK, "")
					g.expect(t, key, bedrockAliasNew, http.StatusTooManyRequests, "budget_exceeded")
				})
				// A level that caps only the requested name keeps counting the
				// alias's spend under it, as it did before the override was
				// judged: the cap on the name the caller asked for (say a
				// public name routed to a deployment name) still fills.
				t.Run("requested_cap_accrues_via_alias", func(t *testing.T) {
					cfg := lv.cfg(map[string]float64{bedrockAliasOld: 0.004})
					g := newOME1005Gateway(t, mechanism.configure, ome1005Setup{keys: keys, budget: &cfg})
					g.expect(t, key, bedrockAliasOld, http.StatusOK, "")
					_, perModel := g.tracker.GetSpend(lv.level, lv.key)
					if len(perModel) != 1 || models.SpendMicros(perModel[bedrockAliasOld]) != models.SpendMicros(bedrockAliasCostUSD) {
						t.Errorf("%s per-model spend = %v, want $%.6f under the capped requested model", lv.level, perModel, bedrockAliasCostUSD)
					}
					g.expect(t, key, bedrockAliasOld, http.StatusTooManyRequests, "budget_exceeded")
				})
				// Both names must pass: a spent cap on the requested name
				// still refuses the alias.
				t.Run("requested_cap_still_applies", func(t *testing.T) {
					cfg := lv.cfg(map[string]float64{bedrockAliasOld: 0.004})
					g := newOME1005Gateway(t, mechanism.configure, ome1005Setup{keys: keys, budget: &cfg})
					g.tracker.RecordSpendUsers(team, []string{"fixture-owner"}, keyName, bedrockAliasOld, nil, 0.005)
					g.expect(t, key, bedrockAliasOld, http.StatusTooManyRequests, "budget_exceeded")
				})
			})
		}
	}
}

// TestOME1005KeylessRBACAudit pins the keyless path (the RBAC default role):
// an alias is refused when the role holds only OLD, and when the role holds
// both it is served, its request log keeps the requested name and records
// the resolved one.
func TestOME1005KeylessRBACAudit(t *testing.T) {
	anyProvider := "providers:*"
	for _, mechanism := range bedrockAliasMechanisms {
		t.Run(mechanism.name, func(t *testing.T) {
			t.Run("old_only_default_role_refused", func(t *testing.T) {
				g := newOME1005Gateway(t, mechanism.configure, ome1005Setup{rbac: &config.RBACConfig{
					Enabled: true, DefaultRole: "old-only",
					Roles: map[string]config.RBACRoleConfig{"old-only": {Permissions: []string{"models:" + bedrockAliasOld, anyProvider}}},
				}})
				g.expect(t, "", bedrockAliasNew, http.StatusForbidden, "permission_denied")
				g.expect(t, "", bedrockAliasOld, http.StatusForbidden, "permission_denied")
			})
			t.Run("both_default_role_logged", func(t *testing.T) {
				sink := startR7LogSink(t)
				flusher := loggingplugin.NewLogFlusher(sink.URL, "", time.Hour, 100)
				logger := loggingplugin.New(config.RequestLoggingConfig{Enabled: true}, nil)
				logger.SetFlusher(flusher)
				t.Cleanup(logger.Close)
				g := newOME1005Gateway(t, mechanism.configure, ome1005Setup{extra: []pipeline.Plugin{logger}, rbac: &config.RBACConfig{
					Enabled: true, DefaultRole: "both",
					Roles: map[string]config.RBACRoleConfig{"both": {Permissions: []string{"models:" + bedrockAliasOld, "models:" + bedrockAliasNew, anyProvider}}},
				}})
				g.expect(t, "", bedrockAliasOld, http.StatusOK, "")
				ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
				defer cancel()
				flusher.Close(ctx)
				sink.mu.Lock()
				defer sink.mu.Unlock()
				if len(sink.entries) != 1 {
					t.Fatalf("request logs = %d, want 1", len(sink.entries))
				}
				row := sink.entries[0]
				if row["model"] != bedrockAliasOld || row["resolved_model"] != bedrockAliasARN {
					t.Errorf("request log model=%v resolved_model=%v, want the requested %q and the resolved %q", row["model"], row["resolved_model"], bedrockAliasOld, bedrockAliasARN)
				}
			})
		})
	}
}

// TestOME1005OrgPerModelBudgetResolvedModel pins the per-org (tenant)
// per-model budget scope at the team and key levels (tenant budgets have no
// org-level per_model): the resolved model's cap applies through the alias.
func TestOME1005OrgPerModelBudgetResolvedModel(t *testing.T) {
	const org, keyName, team = "org-ome1005", "org-budget-key", "org-team"
	keys := []config.AuthKeyConfig{ome1005Key(keyName, map[string]string{"org_id": org, "team": team})}
	levels := map[string]func(*tenant.BudgetLevelConfig) *tenant.BudgetsConfig{
		"team": func(lc *tenant.BudgetLevelConfig) *tenant.BudgetsConfig {
			return &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "total", Teams: map[string]*tenant.BudgetLevelConfig{team: lc}}
		},
		"key": func(lc *tenant.BudgetLevelConfig) *tenant.BudgetsConfig {
			return &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "total", Keys: map[string]*tenant.BudgetLevelConfig{keyName: lc}}
		},
	}
	key := "fixture-" + keyName
	for _, mechanism := range bedrockAliasMechanisms {
		for _, level := range []string{"team", "key"} {
			t.Run(mechanism.name+"/"+level, func(t *testing.T) {
				for _, first := range []string{bedrockAliasOld, bedrockAliasNew} {
					name := "via_alias"
					if first == bedrockAliasNew {
						name = "direct_unchanged"
					}
					t.Run(name, func(t *testing.T) {
						store := tenant.NewStore()
						if err := store.Set(org, &tenant.OrgConfig{Budgets: levels[level](&tenant.BudgetLevelConfig{
							Limit: 1, PerModel: map[string]float64{bedrockAliasNew: 0.004},
						})}); err != nil {
							t.Fatal(err)
						}
						budget := budgetplugin.New(nil, budgetplugin.NewPricingLookup(nil), false, store)
						g := newOME1005Gateway(t, mechanism.configure, ome1005Setup{keys: keys, extra: []pipeline.Plugin{budget}})
						g.expect(t, key, first, http.StatusOK, "")
						// NEW's $0.004 cap is spent: neither name may reach
						// it after the alias; a direct request is held to
						// its own cap, as before.
						if first == bedrockAliasOld {
							g.expect(t, key, bedrockAliasOld, http.StatusTooManyRequests, "org_budget_exceeded")
						}
						g.expect(t, key, bedrockAliasNew, http.StatusTooManyRequests, "org_budget_exceeded")
					})
				}
				// A level that caps only the requested name keeps counting
				// the alias's spend under it.
				t.Run("requested_cap_accrues_via_alias", func(t *testing.T) {
					store := tenant.NewStore()
					if err := store.Set(org, &tenant.OrgConfig{Budgets: levels[level](&tenant.BudgetLevelConfig{
						Limit: 1, PerModel: map[string]float64{bedrockAliasOld: 0.004},
					})}); err != nil {
						t.Fatal(err)
					}
					budget := budgetplugin.New(nil, budgetplugin.NewPricingLookup(nil), false, store)
					g := newOME1005Gateway(t, mechanism.configure, ome1005Setup{keys: keys, extra: []pipeline.Plugin{budget}})
					g.expect(t, key, bedrockAliasOld, http.StatusOK, "")
					g.expect(t, key, bedrockAliasOld, http.StatusTooManyRequests, "org_budget_exceeded")
				})
			})
		}
	}
}

// TestOME1005RequestFallbackAlias pins the request's model fallback list
// (models[]) at provider resolution: a fallback entry that a routing target
// overrides is judged on the model it sends, as the primary route is. The
// key may use the name it asked for (one no provider serves) and OLD, never
// NEW.
func TestOME1005RequestFallbackAlias(t *testing.T) {
	const unserved = "bedrock/arn:aws:bedrock:us-east-1:000000000000:inference-profile/us.retired-fixture"
	keys := []config.AuthKeyConfig{ome1005Key("fallback-old", map[string]string{"role": "old-only"}, unserved, bedrockAliasOld)}
	rbacCfg := &config.RBACConfig{Enabled: true, DefaultRole: "nobody", Roles: map[string]config.RBACRoleConfig{
		"old-only": {Permissions: []string{"models:" + unserved, "models:" + bedrockAliasOld, "providers:*"}},
	}}
	route := bedrockAliasMechanisms[0].configure // routing.targets: conditional routes are not walked for fallbacks
	for _, s := range []struct {
		name  string
		setup ome1005Setup
		code  string
	}{
		{"allowed_models", ome1005Setup{keys: keys}, "model_not_permitted"},
		{"rbac", ome1005Setup{keys: []config.AuthKeyConfig{ome1005Key("fallback-old", map[string]string{"role": "old-only"})}, rbac: rbacCfg}, "permission_denied"},
	} {
		t.Run(s.name, func(t *testing.T) {
			g := newOME1005Gateway(t, route, s.setup)
			// The control: OLD asked for directly is refused.
			g.expect(t, "fixture-fallback-old", bedrockAliasOld, http.StatusForbidden, s.code)
			body := fmt.Sprintf(`{"model":%q,"models":[%q],"messages":[{"role":"user","content":"hi"}]}`, unserved, bedrockAliasOld)
			r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
			r.Header.Set("Content-Type", "application/json")
			r.Header.Set("Authorization", "Bearer fixture-fallback-old")
			before, _ := g.up.calls()
			w := httptest.NewRecorder()
			g.srv.httpServer.Handler.ServeHTTP(w, r)
			after, _ := g.up.calls()
			if w.Code != http.StatusForbidden || r7Code(w) != s.code {
				t.Errorf("fallback to OLD (routed to NEW): status %d code %q, want 403 %s: %s", w.Code, r7Code(w), s.code, w.Body)
			}
			if len(after) != len(before) {
				t.Errorf("refused fallback made %d upstream calls, want none", len(after)-len(before))
			}
		})
	}
}

// TestOME1005FallbackServedSpendBooking pins where an alias's spend is booked
// when the routed model fails and a configured model fallback serves the
// request: under the model that served it, not under the routed model that
// served nothing.
func TestOME1005FallbackServedSpendBooking(t *testing.T) {
	const (
		providerID = "fw-ome1005"
		old        = "ome1005-alias-old"
		served     = "ome1005-fallback-served"
	)
	up := startOKHost(t, providerID, []string{okDown, served})
	cfg := config.DefaultConfig()
	off := false
	cfg.Providers[providerID] = config.ProviderConfig{APIFormat: "openai", BaseURL: up.URL, Models: []string{okDown, served}, AutoDiscover: &off, Local: &off}
	cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{old: {{Provider: providerID, ModelOverride: okDown}}}
	cfg.Routing.ModelFallbacks = map[string][]string{old: {served}}
	cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 3, OnStatusCodes: []int{http.StatusBadGateway}}
	rate := 2e-6
	cfg.ModelDatabase.Overrides = map[string]config.ModelOverrideConfig{
		okDown: {Mode: "chat", Provider: providerID, Pricing: &config.PricingOverrideConfig{InputPerToken: &rate, OutputPerToken: &rate}},
		served: {Mode: "chat", Provider: providerID, Pricing: &config.PricingOverrideConfig{InputPerToken: &rate, OutputPerToken: &rate}},
	}
	mdb := testModelDBPtr()
	mdb.Store(modeldb.New(nil, ConvertModelOverrides(cfg.ModelDatabase.Overrides)))
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("registry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })
	tracker := budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, DefaultPeriod: "total", Org: &config.BudgetLevelConfig{Limit: 1}})
	engine := pipeline.NewEngine(costplugin.New(true, mdb.Load, nil, nil),
		budgetplugin.New(tracker, budgetplugin.NewPricingLookup(nil), true, nil))
	srv := New(cfg, "", registry, engine, nil, nil, nil, nil, mdb, nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	w := bedrockAliasChat(srv, "", old)
	if w.Code != http.StatusOK {
		t.Fatalf("status %d, want 200 from the fallback: %s", w.Code, w.Body)
	}
	if seen, _ := up.calls(); len(seen) != 2 {
		t.Fatalf("upstream calls = %q, want the failed routed model then the fallback", seen)
	}
	total, perModel := tracker.GetSpend("org", "")
	if total <= 0 || len(perModel) != 1 || perModel[served] != total {
		t.Errorf("org spend %v per model %v, want it all under %q, the model that served the request", total, perModel, served)
	}
}

// TestOME1005AsyncAlias pins an async job (x-agentcc-async), which runs the
// pipeline on a clone of the request: it is held to both names as the
// request is, and its spend is booked under the routed model.
func TestOME1005AsyncAlias(t *testing.T) {
	anyProvider := "providers:*"
	rbacCfg := &config.RBACConfig{Enabled: true, DefaultRole: "nobody", Roles: map[string]config.RBACRoleConfig{
		"old-only": {Permissions: []string{"models:" + bedrockAliasOld, anyProvider}},
		"both":     {Permissions: []string{"models:" + bedrockAliasOld, "models:" + bedrockAliasNew, anyProvider}},
	}}
	keys := []config.AuthKeyConfig{
		ome1005Key("async-old", map[string]string{"role": "old-only"}),
		ome1005Key("async-both", map[string]string{"role": "both"}),
	}
	body := fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":"hi"}]}`, bedrockAliasOld)
	async := map[string]string{"x-agentcc-async": "true"}
	for _, mechanism := range bedrockAliasMechanisms {
		t.Run(mechanism.name, func(t *testing.T) {
			budgetCfg := config.BudgetsConfig{Enabled: true, DefaultPeriod: "total",
				Keys: map[string]config.BudgetLevelConfig{"async-both": {Limit: 1, PerModel: map[string]float64{bedrockAliasNew: 1}}}}
			g := newOME1005Gateway(t, mechanism.configure, ome1005Setup{keys: keys, rbac: rbacCfg, budget: &budgetCfg})

			w := objCall(t, g.srv, "POST", "/v1/chat/completions", "fixture-async-old", body, async)
			if w.Code == http.StatusAccepted {
				job := waitAsyncJob(t, g.srv, "fixture-async-old", mediaDecode(t, w)["job_id"].(string))
				if job["status"] == "completed" {
					t.Errorf("async alias job for an OLD-only role completed, want it refused: %v", job)
				}
			} else if w.Code != http.StatusForbidden {
				t.Errorf("async alias request for an OLD-only role: status %d, want 403 or a refused job: %s", w.Code, w.Body)
			}
			if seen, _ := g.up.calls(); len(seen) != 0 {
				t.Errorf("refused async alias reached the upstream: %q", seen)
			}

			w = objCall(t, g.srv, "POST", "/v1/chat/completions", "fixture-async-both", body, async)
			if w.Code != http.StatusAccepted {
				t.Fatalf("async alias request for a role allowed both: status %d, want 202: %s", w.Code, w.Body)
			}
			job := waitAsyncJob(t, g.srv, "fixture-async-both", mediaDecode(t, w)["job_id"].(string))
			if job["status"] != "completed" {
				t.Fatalf("async alias job status %v, want completed: %v", job["status"], job)
			}
			if _, perModel := g.tracker.GetSpend("key", "async-both"); len(perModel) != 1 || perModel[bedrockAliasNew] <= 0 {
				t.Errorf("async job per-model spend = %v, want it under the routed %s", perModel, bedrockAliasNew)
			}
		})
	}
}

// TestOME1005NonChatKeyACL pins an endpoint routed without chat's
// resolveRoute (embeddings): the auth plugin holds the key's allowed_models
// and RBAC holds the role to both names, with a direct denial's shape.
func TestOME1005NonChatKeyACL(t *testing.T) {
	const (
		providerID = "oai-ome1005"
		oldEmbed   = "ome1005-embed-old"
		newEmbed   = "ome1005-embed-new"
	)
	up := startOKHost(t, providerID, []string{newEmbed})
	cfg := config.DefaultConfig()
	off := false
	cfg.Providers[providerID] = config.ProviderConfig{APIFormat: "openai", BaseURL: up.URL, Models: []string{newEmbed}, AutoDiscover: &off, Local: &off}
	cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{oldEmbed: {{Provider: providerID, ModelOverride: newEmbed}}}
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		ome1005Key("embed-old", nil, oldEmbed),
		ome1005Key("embed-both", nil, oldEmbed, newEmbed),
		ome1005Key("embed-role-old", map[string]string{"role": "old-only"}),
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("registry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	store := rbacpkg.NewStore(config.RBACConfig{Enabled: true, DefaultRole: "all", Roles: map[string]config.RBACRoleConfig{
		"all":      {Permissions: []string{"*"}},
		"old-only": {Permissions: []string{"models:" + oldEmbed, "providers:*"}},
	}})
	mdb := testModelDBPtr()
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keyStore, true), rbacplugin.New(store, true)), keyStore, nil, nil, nil, mdb, nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	embed := func(key, model string) *httptest.ResponseRecorder {
		return objCall(t, srv, "POST", "/v1/embeddings", "fixture-"+key, fmt.Sprintf(`{"model":%q,"input":"hi"}`, model), nil)
	}
	shape := func(w *httptest.ResponseRecorder) string {
		var e models.ErrorResponse
		_ = json.Unmarshal(w.Body.Bytes(), &e)
		return fmt.Sprintf("%d %s %s %v", w.Code, e.Error.Type, e.Error.Code, e.Error.Metadata)
	}
	direct := embed("embed-old", newEmbed)
	if direct.Code != http.StatusForbidden {
		t.Fatalf("direct %s for an OLD-only key: status %d, want 403: %s", newEmbed, direct.Code, direct.Body)
	}
	if got := embed("embed-old", oldEmbed); shape(got) != shape(direct) {
		t.Errorf("alias for an OLD-only key = %s, want the direct denial's %s: %s", shape(got), shape(direct), got.Body)
	}
	if got := embed("embed-both", oldEmbed); got.Code != http.StatusOK {
		t.Errorf("alias for a key allowed both: status %d, want 200: %s", got.Code, got.Body)
	}
	roleDirect := embed("embed-role-old", newEmbed)
	if got := embed("embed-role-old", oldEmbed); roleDirect.Code != http.StatusForbidden || shape(got) != shape(roleDirect) {
		t.Errorf("alias for an OLD-only role = %s, want the direct denial's %s", shape(got), shape(roleDirect))
	}
	if seen, _ := up.calls(); len(seen) != 1 {
		t.Errorf("upstream calls = %q, want only the allowed embedding", seen)
	}
}
