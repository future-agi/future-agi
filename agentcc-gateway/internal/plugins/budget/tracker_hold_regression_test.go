package budget

// OME-1159: the node's own budgets (budgets: in the gateway's config, the
// node tracker) are seeded by the same start-up spend seed as the org
// budgets (seedNodeTracker), so until it succeeds their counters start at
// zero. A call held to a blocking (hard) node level of the seeded period is
// refused 503 budget_state_unavailable while the seed is pending; a soft
// (warn-only) level, a level of another period, a level the call is not held
// to and an org with budgets.fail_mode=open are not held; MarkSpendSeeded
// lifts the hold and the level blocks as before (429 budget_exceeded).

import (
	"context"
	"net/http"
	"strings"
	"testing"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func ome1159TrackerPlugin(cfg config.BudgetsConfig, store *tenant.Store) (*Plugin, *budgetpkg.Tracker) {
	if cfg.DefaultPeriod == "" {
		cfg.DefaultPeriod = "monthly"
	}
	cfg.Enabled = true
	tracker := budgetpkg.NewTracker(cfg)
	if store == nil {
		store = tenant.NewStore()
	}
	return New(tracker, NewPricingLookup(nil), true, store), tracker
}

func ome1159TrackerReq(p *Plugin, org, team string) *models.APIError {
	rc := &models.RequestContext{Model: "gpt-4o", Provider: "openai", Metadata: map[string]string{}}
	if org != "" {
		rc.Metadata[tenant.MetadataKeyOrgID] = org
	}
	if team != "" {
		rc.Metadata["key_team"] = team
	}
	return p.ProcessRequest(context.Background(), rc).Error
}

func ome1159WantSeedHold(t *testing.T, what string, err *models.APIError, name string) {
	t.Helper()
	if err == nil {
		t.Fatalf("%s: admitted while the spend seed is pending: an exhausted node budget counts from zero and admits again (want 503 budget_state_unavailable)", what)
	}
	if err.Status != http.StatusServiceUnavailable || err.Code != "budget_state_unavailable" {
		t.Fatalf("%s: %d %s %q, want 503 budget_state_unavailable", what, err.Status, err.Code, err.Message)
	}
	if meta, ok := err.Metadata.(models.PaymentMeta); !ok || meta.RemedyHint != "retry" || meta.Reason != models.ReasonRedisUnavailable {
		t.Fatalf("%s: refusal metadata %+v, want remedy_hint retry and reason redis_unavailable", what, err.Metadata)
	}
	if !strings.HasPrefix(err.Message, "The "+name+" cannot be checked right now") || !strings.HasSuffix(err.Message, "Retry shortly.") || err.RetryAfterSec <= 0 {
		t.Fatalf("%s: refusal %q (Retry-After %d), want it to name the %s", what, err.Message, err.RetryAfterSec, name)
	}
}

// RED at 1a6f306e: the node tracker's org level, exhausted by the spend the
// seed has not read yet, admits a call while the seed is pending.
func TestOME1159NodeTrackerBudgetFailsClosedUntilTheSeedSucceeds(t *testing.T) {
	p, tracker := ome1159TrackerPlugin(config.BudgetsConfig{
		Org:   &config.BudgetLevelConfig{Limit: 5},
		Teams: map[string]config.BudgetLevelConfig{"eng": {Limit: 5}},
	}, nil)
	p.RequireSpendSeed()
	ome1159WantSeedHold(t, "node org level", ome1159TrackerReq(p, "", ""), "org budget")
	ome1159WantSeedHold(t, "node org level, call from an org", ome1159TrackerReq(p, "org-a", "eng"), "org budget")

	// The seed reads the recorded spend ($6, over the $5 limit) and lifts the hold.
	tracker.SeedSpend("org", "", 6, nil)
	p.MarkSpendSeeded()
	err := ome1159TrackerReq(p, "", "")
	if err == nil || err.Status != http.StatusTooManyRequests || err.Code != "budget_exceeded" {
		t.Fatalf("after the seed: %+v, want 429 budget_exceeded against the seeded spend", err)
	}
}

func TestOME1159NodeTrackerHoldNamesTheLevel(t *testing.T) {
	p, _ := ome1159TrackerPlugin(config.BudgetsConfig{
		Teams: map[string]config.BudgetLevelConfig{"eng": {Limit: 5}},
	}, nil)
	p.RequireSpendSeed()
	ome1159WantSeedHold(t, "node team level", ome1159TrackerReq(p, "", "eng"), "team 'eng' budget")
	// GUARD: a call held to no node level is served.
	if err := ome1159TrackerReq(p, "", "ops"); err != nil {
		t.Fatalf("a call held to no node budget level was refused while the seed is pending: %d %s", err.Status, err.Code)
	}
	p.MarkSpendSeeded()
	if err := ome1159TrackerReq(p, "", "eng"); err != nil {
		t.Fatalf("after the seed a team under its budget was refused: %d %s", err.Status, err.Code)
	}
}

// A level that counts over another period than the node's default is held too.
func TestNodeTrackerHoldsALevelOfAnotherPeriod(t *testing.T) {
	p, _ := ome1159TrackerPlugin(config.BudgetsConfig{DefaultPeriod: "monthly",
		Org: &config.BudgetLevelConfig{Limit: 5, Period: "daily"}}, nil)
	p.RequireSpendSeed()
	ome1159WantSeedHold(t, "daily node level", ome1159TrackerReq(p, "", ""), "org budget")
	p.SpendSeedRead([]string{"monthly"}, []string{"daily"})
	ome1159WantSeedHold(t, "daily node level, monthly read", ome1159TrackerReq(p, "", ""), "org budget")
	p.SpendSeedRead([]string{"monthly", "daily"}, nil)
	if err := ome1159TrackerReq(p, "", ""); err != nil {
		t.Fatalf("once the daily spend is read: %d %s", err.Status, err.Code)
	}
}

// GUARD: a per-model-only hard level is held for that model only.
func TestOME1159NodeTrackerHoldsAPerModelLevelForItsModel(t *testing.T) {
	p, _ := ome1159TrackerPlugin(config.BudgetsConfig{
		Org: &config.BudgetLevelConfig{PerModel: map[string]float64{"gpt-4o": 5}},
	}, nil)
	p.RequireSpendSeed()
	ome1159WantSeedHold(t, "node per-model level", ome1159TrackerReq(p, "", ""), "org budget")
	rc := &models.RequestContext{Model: "gpt-4o-mini", Provider: "openai", Metadata: map[string]string{}}
	if err := p.ProcessRequest(context.Background(), rc).Error; err != nil {
		t.Fatalf("a model with no per-model budget was held: %d %s", err.Status, err.Code)
	}
}

// GUARDs: not held while the seed is pending.
func TestOME1159NodeTrackerHoldSparesNonBlockingLevels(t *testing.T) {
	soft := false
	for _, tc := range []struct {
		name string
		cfg  config.BudgetsConfig
		org  string
	}{
		{"soft (warn-only) level", config.BudgetsConfig{Org: &config.BudgetLevelConfig{Limit: 5, Hard: &soft}}, ""},
		{"no limit", config.BudgetsConfig{Org: &config.BudgetLevelConfig{}}, ""},
		{"no node budget", config.BudgetsConfig{}, ""},
		{"org with budgets.fail_mode=open", config.BudgetsConfig{Org: &config.BudgetLevelConfig{Limit: 5}}, "org-open"},
	} {
		store := tenant.NewStore()
		store.Set("org-open", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, FailMode: "open"}})
		p, _ := ome1159TrackerPlugin(tc.cfg, store)
		p.RequireSpendSeed()
		if err := ome1159TrackerReq(p, tc.org, ""); err != nil {
			t.Errorf("%s: held while the seed is pending: %d %s %q", tc.name, err.Status, err.Code, err.Message)
		}
	}
}

// A fallback or failover hop to a model with an exhausted node per-model
// limit is held too while the seed is pending; a hop to a model with no node
// limit is not.
func TestOME1159NodeTrackerHoldsAHopToAModelWithALimit(t *testing.T) {
	p, _ := ome1159TrackerPlugin(config.BudgetsConfig{
		Org: &config.BudgetLevelConfig{PerModel: map[string]float64{"model-b": 5}},
	}, nil)
	p.RequireSpendSeed()
	rc := &models.RequestContext{Model: "gpt-4o", Provider: "openai", Metadata: map[string]string{}}
	if err := p.ProcessRequest(context.Background(), rc).Error; err != nil {
		t.Fatalf("the first target has no node limit but was held: %d %s", err.Status, err.Code)
	}
	ome1159WantSeedHold(t, "hop to a model with a node per-model limit", p.CheckHop(context.Background(), rc, "", "model-b"), "org budget")
	if err := p.CheckHop(context.Background(), rc, "", "gpt-4o-mini"); err != nil {
		t.Fatalf("a hop to a model with no node limit was held: %d %s", err.Status, err.Code)
	}
	p.MarkSpendSeeded()
	if err := p.CheckHop(context.Background(), rc, "", "model-b"); err != nil {
		t.Fatalf("after the seed a hop under its per-model budget was refused: %d %s", err.Status, err.Code)
	}
}
