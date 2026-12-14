package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// alias-target-guard (fi-sec F2): a per-model budget refusal on the model an alias
// routes to names the model the caller asked for, as the other gateway-guard
// refusals do (RBAC: "model 'OLD' as routed"), and never the routed target:
// the refusal would otherwise reveal where the alias points. The status and
// code are those of a direct refusal.

// o1057RefusalMessage is the refusal's error message.
func o1057RefusalMessage(t *testing.T, w *httptest.ResponseRecorder) string {
	t.Helper()
	var e models.ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &e); err != nil {
		t.Fatalf("refusal body is not an error response: %v: %s", err, w.Body)
	}
	return e.Error.Message
}

// o1057AssertNamesRequested checks that a refusal of OLD routed to NEW names
// OLD (as routed) and that neither its body nor any response header names
// the routed target.
func o1057AssertNamesRequested(t *testing.T, w *httptest.ResponseRecorder) {
	t.Helper()
	msg := o1057RefusalMessage(t, w)
	if want := "model '" + bedrockAliasOld + "' as routed"; !strings.Contains(msg, want) {
		t.Errorf("refusal message %q does not name the requested model (want %q)", msg, want)
	}
	if strings.Contains(w.Body.String(), bedrockAliasARN) {
		t.Errorf("refusal body names the routed target %q: %s", bedrockAliasARN, w.Body)
	}
	for name, values := range w.Header() {
		for _, v := range values {
			if strings.Contains(v, bedrockAliasARN) {
				t.Errorf("response header %s = %q names the routed target", name, v)
			}
		}
	}
}

// TestOME1057BudgetRefusalNamesRequestedGlobal covers the global tracker's
// per-model budgets at the key and team levels.
func TestOME1057BudgetRefusalNamesRequestedGlobal(t *testing.T) {
	const keyName, team = "o1057-key", "o1057-team"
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
				// RED: NEW's cap, spent through OLD, refuses OLD naming OLD.
				t.Run("routed_cap_names_requested", func(t *testing.T) {
					cfg := lv.cfg(map[string]float64{bedrockAliasNew: 0.004})
					g := newOME1005Gateway(t, mechanism.configure, ome1005Setup{keys: keys, budget: &cfg})
					g.expect(t, key, bedrockAliasOld, http.StatusOK, "")
					w := g.expect(t, key, bedrockAliasOld, http.StatusTooManyRequests, "budget_exceeded")
					o1057AssertNamesRequested(t, w)
				})
				// Pin: a direct request for NEW names NEW, as before.
				t.Run("direct_names_routed_model", func(t *testing.T) {
					cfg := lv.cfg(map[string]float64{bedrockAliasNew: 0.004})
					g := newOME1005Gateway(t, mechanism.configure, ome1005Setup{keys: keys, budget: &cfg})
					g.expect(t, key, bedrockAliasNew, http.StatusOK, "")
					w := g.expect(t, key, bedrockAliasNew, http.StatusTooManyRequests, "budget_exceeded")
					want := "Budget exceeded for " + lv.level + " '" + lv.key + "'. Raise the limit in Gateway > Budgets; this budget never resets. budget exceeded: " + lv.level + " '" + lv.key + "' has spent $0.01 of $0.00 total limit on model '" + bedrockAliasNew + "'"
					if got := o1057RefusalMessage(t, w); got != want {
						t.Errorf("direct refusal message = %q, want %q", got, want)
					}
				})
				// Pin: a spent cap on the requested name refuses with the
				// message it always had.
				t.Run("requested_cap_message_unchanged", func(t *testing.T) {
					cfg := lv.cfg(map[string]float64{bedrockAliasOld: 0.004})
					g := newOME1005Gateway(t, mechanism.configure, ome1005Setup{keys: keys, budget: &cfg})
					g.tracker.RecordSpendUsers(team, []string{"fixture-owner"}, keyName, bedrockAliasOld, nil, 0.005)
					w := g.expect(t, key, bedrockAliasOld, http.StatusTooManyRequests, "budget_exceeded")
					want := "Budget exceeded for " + lv.level + " '" + lv.key + "'. Raise the limit in Gateway > Budgets; this budget never resets. budget exceeded: " + lv.level + " '" + lv.key + "' has spent $0.01 of $0.00 total limit on model '" + bedrockAliasOld + "'"
					if got := o1057RefusalMessage(t, w); got != want {
						t.Errorf("requested-cap refusal message = %q, want %q", got, want)
					}
				})
			})
		}
	}
}

// TestOME1057BudgetRefusalNamesRequestedOrg covers the per-org (tenant)
// hierarchical per-model budgets at the team and key levels, for a block
// level and for a throttle level's budget_throttled refusal.
func TestOME1057BudgetRefusalNamesRequestedOrg(t *testing.T) {
	const org, keyName, team = "org-o1057", "o1057-org-key", "o1057-org-team"
	keys := []config.AuthKeyConfig{ome1005Key(keyName, map[string]string{"org_id": org, "team": team})}
	levels := map[string]func(*tenant.BudgetLevelConfig) *tenant.BudgetsConfig{
		"team": func(lc *tenant.BudgetLevelConfig) *tenant.BudgetsConfig {
			return &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "total", Teams: map[string]*tenant.BudgetLevelConfig{team: lc}}
		},
		"key": func(lc *tenant.BudgetLevelConfig) *tenant.BudgetsConfig {
			return &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "total", Keys: map[string]*tenant.BudgetLevelConfig{keyName: lc}}
		},
	}
	levelKey := map[string]string{"team": team, "key": keyName}
	key := "fixture-" + keyName
	gateway := func(t *testing.T, configure func(*config.RoutingConfig), level string, lc *tenant.BudgetLevelConfig) *ome1005Gateway {
		t.Helper()
		store := tenant.NewStore()
		if err := store.Set(org, &tenant.OrgConfig{Budgets: levels[level](lc)}); err != nil {
			t.Fatal(err)
		}
		budget := budgetplugin.New(nil, budgetplugin.NewPricingLookup(nil), false, store)
		return newOME1005Gateway(t, configure, ome1005Setup{keys: keys, extra: []pipeline.Plugin{budget}})
	}
	for _, mechanism := range bedrockAliasMechanisms {
		for _, level := range []string{"team", "key"} {
			t.Run(mechanism.name+"/"+level, func(t *testing.T) {
				// RED: NEW's cap, spent through OLD, refuses OLD naming OLD.
				t.Run("routed_cap_names_requested", func(t *testing.T) {
					g := gateway(t, mechanism.configure, level, &tenant.BudgetLevelConfig{
						Limit: 1, PerModel: map[string]float64{bedrockAliasNew: 0.004},
					})
					g.expect(t, key, bedrockAliasOld, http.StatusOK, "")
					w := g.expect(t, key, bedrockAliasOld, http.StatusTooManyRequests, "org_budget_exceeded")
					o1057AssertNamesRequested(t, w)
				})
				// RED: a throttle level past NEW's cap gives its throttled
				// refusal the same message.
				t.Run("routed_cap_throttled_names_requested", func(t *testing.T) {
					g := gateway(t, mechanism.configure, level, &tenant.BudgetLevelConfig{
						Limit: 1, PerModel: map[string]float64{bedrockAliasNew: 0.004},
						Action: tenant.BudgetActionThrottle, ThrottleRPM: 1,
					})
					g.expect(t, key, bedrockAliasOld, http.StatusOK, "")
					// Past the cap, one request a minute is admitted; a
					// minute boundary may admit one more.
					var w *httptest.ResponseRecorder
					for i := 0; i < 3 && (w == nil || w.Code == http.StatusOK); i++ {
						w = bedrockAliasChat(g.srv, key, bedrockAliasOld)
					}
					if w.Code != http.StatusTooManyRequests || r7Code(w) != "budget_throttled" {
						t.Fatalf("throttled alias: status %d code %q, want 429 budget_throttled: %s", w.Code, r7Code(w), w.Body)
					}
					o1057AssertNamesRequested(t, w)
				})
				// Pin: a direct request for NEW names NEW, as before.
				t.Run("direct_names_routed_model", func(t *testing.T) {
					g := gateway(t, mechanism.configure, level, &tenant.BudgetLevelConfig{
						Limit: 1, PerModel: map[string]float64{bedrockAliasNew: 0.004},
					})
					g.expect(t, key, bedrockAliasNew, http.StatusOK, "")
					w := g.expect(t, key, bedrockAliasNew, http.StatusTooManyRequests, "org_budget_exceeded")
					want := "Budget exceeded for " + level + " '" + levelKey[level] + "'. Raise the limit in Gateway > Budgets; this budget never resets. " + level + " '" + levelKey[level] + "' per-model budget exceeded: model '" + bedrockAliasNew + "' spent $0.005 of $0.004 total limit. The budget never resets and is exhausted until it is raised."
					if got := o1057RefusalMessage(t, w); got != want {
						t.Errorf("direct refusal message = %q, want %q", got, want)
					}
				})
				// Pin: a spent cap on the requested name refuses with the
				// message it always had.
				t.Run("requested_cap_message_unchanged", func(t *testing.T) {
					g := gateway(t, mechanism.configure, level, &tenant.BudgetLevelConfig{
						Limit: 1, PerModel: map[string]float64{bedrockAliasOld: 0.004},
					})
					g.expect(t, key, bedrockAliasOld, http.StatusOK, "")
					w := g.expect(t, key, bedrockAliasOld, http.StatusTooManyRequests, "org_budget_exceeded")
					want := "Budget exceeded for " + level + " '" + levelKey[level] + "'. Raise the limit in Gateway > Budgets; this budget never resets. " + level + " '" + levelKey[level] + "' per-model budget exceeded: model '" + bedrockAliasOld + "' spent $0.005 of $0.004 total limit. The budget never resets and is exhausted until it is raised."
					if got := o1057RefusalMessage(t, w); got != want {
						t.Errorf("requested-cap refusal message = %q, want %q", got, want)
					}
				})
			})
		}
	}
}
