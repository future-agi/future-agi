package budget

// gateway-v2 (gwdurable5): a fallback or failover hop (CheckHop) is held to the
// org's blocking budget levels of the seeded period exactly as the first
// attempt is (checkLevel's unseededBudget): while the start-up spend seed is
// pending, or the org is a held late org, a counter starts from zero, so an
// exhausted org, team, user, key or tag budget would admit the hop's call.
// The first attempt here is admitted before the org's config arrives (the
// late-config window); the hop is checked against the config that arrived.

import (
	"context"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const ome1159HopOrg = "org-hop"

// ome1159HopRC is a request from team eng, user alice, key svc-a with tag
// project=atlas for gpt-4o-mini; its hops go to model-b.
func ome1159HopRC() *models.RequestContext {
	rc := makeRC("gpt-4o-mini", "openai", map[string]string{
		tenant.MetadataKeyOrgID: ome1159HopOrg, "key_team": "eng",
		"auth_key_name": "svc-a", "tag:project": "atlas",
	})
	rc.UserID = "alice"
	return rc
}

// ome1159HopLevels are one blocking level each, exhausted by spend the seed
// has not read, with a per-model limit for the hop's model where the level
// kind has one.
func ome1159HopLevels() []struct {
	name    string
	held    string
	budgets func() *tenant.BudgetsConfig
} {
	one := func(key string, perModel bool) map[string]*tenant.BudgetLevelConfig {
		l := &tenant.BudgetLevelConfig{Limit: 5}
		if perModel {
			l.PerModel = map[string]float64{"model-b": 5}
		}
		return map[string]*tenant.BudgetLevelConfig{key: l}
	}
	return []struct {
		name    string
		held    string
		budgets func() *tenant.BudgetsConfig
	}{
		{"org", "org budget", func() *tenant.BudgetsConfig {
			return &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, HardLimit: true}
		}},
		{"team", "team 'eng' budget", func() *tenant.BudgetsConfig {
			return &tenant.BudgetsConfig{Enabled: true, Teams: one("eng", true)}
		}},
		{"team without a limit for the hop's model", "team 'eng' budget", func() *tenant.BudgetsConfig {
			return &tenant.BudgetsConfig{Enabled: true, Teams: one("eng", false)}
		}},
		{"user", "user 'alice' budget", func() *tenant.BudgetsConfig {
			return &tenant.BudgetsConfig{Enabled: true, Users: one("alice", true)}
		}},
		{"key", "key 'svc-a' budget", func() *tenant.BudgetsConfig {
			return &tenant.BudgetsConfig{Enabled: true, Keys: one("svc-a", true)}
		}},
		{"tag", "tag 'project:atlas' budget", func() *tenant.BudgetsConfig {
			return &tenant.BudgetsConfig{Enabled: true, Tags: one("project:atlas", true)}
		}},
	}
}

// ome1159HopAdmitted is a node whose first attempt was admitted before the
// org's config arrived; the config (budgets) arrives before the hop.
func ome1159HopAdmitted(t *testing.T, budgets *tenant.BudgetsConfig) (*Plugin, *models.RequestContext) {
	t.Helper()
	store := tenant.NewStore()
	p := New(nil, testPricing(), false, store)
	rc := ome1159HopRC()
	if err := p.ProcessRequest(context.Background(), rc).Error; err != nil {
		t.Fatalf("first attempt with no org config yet: %d %s", err.Status, err.Code)
	}
	store.Set(ome1159HopOrg, &tenant.OrgConfig{Budgets: budgets})
	return p, rc
}

// RED at 7b262be7: the hop skips the org-level seed hold and is admitted.
func TestOME1159AFallbackHopIsHeldLikeTheFirstAttemptUntilTheSeed(t *testing.T) {
	for _, lv := range ome1159HopLevels() {
		t.Run(lv.name, func(t *testing.T) {
			p, rc := ome1159HopAdmitted(t, lv.budgets())
			p.RequireSpendSeed()
			ome1159WantSeedHold(t, "hop while the seed is pending", p.CheckHop(context.Background(), rc, "openai", "model-b"), lv.held)
			// The first attempt itself is held the same way (same refusal).
			ome1159WantSeedHold(t, "first attempt while the seed is pending", p.ProcessRequest(context.Background(), ome1159HopRC()).Error, lv.held)

			// A late org stays held after the summary's seed until its own.
			p.HoldLateOrg(ome1159HopOrg)
			p.MarkSpendSeeded()
			ome1159WantSeedHold(t, "hop of a held late org", p.CheckHop(context.Background(), rc, "openai", "model-b"), lv.held)
			p.ReleaseLateOrg(ome1159HopOrg)
			if err := p.CheckHop(context.Background(), rc, "openai", "model-b"); err != nil {
				t.Fatalf("after the seed a hop under its budgets was refused: %d %s %q", err.Status, err.Code, err.Message)
			}
		})
	}
}

// GUARD: after the seed a hop past a blocking per-model limit gets the
// normal 429 org_budget_exceeded, not the hold.
func TestOME1159AfterTheSeedAHopPastItsLimitGetsTheNormalBlock(t *testing.T) {
	for _, lv := range ome1159HopLevels() {
		if lv.name == "org" || lv.name == "team without a limit for the hop's model" {
			continue // no per-model limit for the hop's model: CheckHop has no limit to block on
		}
		t.Run(lv.name, func(t *testing.T) {
			p, rc := ome1159HopAdmitted(t, lv.budgets())
			p.RequireSpendSeed()
			p.MarkSpendSeeded()
			spend := ome1159HopRC()
			spend.Model = "model-b"
			spend.Metadata["cost"] = "5.00"
			spend.Response = &models.ChatCompletionResponse{}
			p.ProcessResponse(context.Background(), spend)
			err := p.CheckHop(context.Background(), rc, "openai", "model-b")
			if err == nil || err.Status != http.StatusTooManyRequests || err.Code != "org_budget_exceeded" {
				t.Fatalf("hop past its per-model limit after the seed: %+v, want 429 org_budget_exceeded", err)
			}
		})
	}
}

// GUARDs: a hop is not held while the seed is pending by an org with
// budgets.fail_mode=open, a warn or throttle level, a level of another
// period than the seed's, a level the call is not held to, or no budget.
func TestOME1159AHopIsNotHeldByALevelTheFirstAttemptIsNotHeldTo(t *testing.T) {
	soft := false
	for _, tc := range []struct {
		name    string
		budgets *tenant.BudgetsConfig
	}{
		{"org with budgets.fail_mode=open", &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, HardLimit: true, FailMode: "open",
			Teams: map[string]*tenant.BudgetLevelConfig{"eng": {Limit: 5, PerModel: map[string]float64{"model-b": 5}}}}},
		{"warn org level", &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5}},
		{"warn team level", &tenant.BudgetsConfig{Enabled: true,
			Teams: map[string]*tenant.BudgetLevelConfig{"eng": {Limit: 5, Hard: &soft, PerModel: map[string]float64{"model-b": 5}}}}},
		{"throttle key level", &tenant.BudgetsConfig{Enabled: true,
			Keys: map[string]*tenant.BudgetLevelConfig{"svc-a": {Limit: 5, Action: tenant.BudgetActionThrottle, ThrottleRPM: 10, PerModel: map[string]float64{"model-b": 5}}}}},
		{"daily org level", &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, HardLimit: true, OrgPeriod: "daily"}},
		{"daily team level", &tenant.BudgetsConfig{Enabled: true,
			Teams: map[string]*tenant.BudgetLevelConfig{"eng": {Limit: 5, Period: "daily", PerModel: map[string]float64{"model-b": 5}}}}},
		{"a team the call is not in", &tenant.BudgetsConfig{Enabled: true,
			Teams: map[string]*tenant.BudgetLevelConfig{"ops": {Limit: 5, PerModel: map[string]float64{"model-b": 5}}}}},
		{"budgets disabled", &tenant.BudgetsConfig{Enabled: false, OrgLimit: 5, HardLimit: true}},
		{"no budgets", nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, rc := ome1159HopAdmitted(t, tc.budgets)
			p.RequireSpendSeed()
			if err := p.CheckHop(context.Background(), rc, "openai", "model-b"); err != nil {
				t.Fatalf("hop held while the seed is pending: %d %s %q", err.Status, err.Code, err.Message)
			}
		})
	}
}
