package budget

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// passes sends up to 20 calls for model, one after another, each answered with
// no cost, and says how many were admitted.
func passes(p *Plugin, call func() *models.RequestContext) int {
	for n := range 20 {
		rc := call()
		if p.ProcessRequest(context.Background(), rc).Error != nil {
			return n
		}
		settle(p, rc, "")
	}
	return 20
}

// Calls with no price close a hard budget at each level: the first is counted at
// the whole limit, and once a call has a cost, each at the dearest so far.
func TestCallsWithNoPriceCloseEachLevel(t *testing.T) {
	block := func(limit float64) *tenant.BudgetLevelConfig {
		return &tenant.BudgetLevelConfig{Limit: limit, Action: tenant.BudgetActionBlock}
	}
	call := func() *models.RequestContext {
		rc := holdRulesRC("in-house")
		rc.Metadata["key_team"], rc.UserID = "blue", "ann"
		return rc
	}
	for name, cfg := range map[string]*tenant.BudgetsConfig{
		"the company": {OrgLimit: 1, OrgPeriod: "daily", Action: tenant.BudgetActionBlock, HardLimit: true},
		"a team":      {Teams: map[string]*tenant.BudgetLevelConfig{"blue": block(1)}},
		"a person":    {Users: map[string]*tenant.BudgetLevelConfig{"ann": block(1)}},
		"a key":       {Keys: map[string]*tenant.BudgetLevelConfig{holdRulesKey: block(1)}},
		"a model of a key": {Keys: map[string]*tenant.BudgetLevelConfig{holdRulesKey: {
			Limit: 100, Action: tenant.BudgetActionBlock, PerModel: map[string]float64{"in-house": 1}}}},
	} {
		cfg.Enabled, cfg.DefaultPeriod = true, "daily"
		t.Run(name, func(t *testing.T) {
			onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
				want := 1
				if name == "a model of a key" && strings.HasSuffix(t.Name(), "/redis") {
					want = 0 // the key's whole limit does not fit in the model's
				}
				if n := passes(build(cfg, stateEstimate(Unpriced)), call); n != want {
					t.Errorf("%d calls passed with nothing booked before, want %d", n, want)
				}
				p := build(cfg, fixedEstimate(0.25))
				settle(p, admit(t, p, call()), "0.25")
				p.SetAdmissionEstimator(stateEstimate(Unpriced))
				if n := passes(p, call); n != 3 {
					t.Errorf("%d calls passed beside one of $0.25 on $1, want 3", n)
				}
			})
		})
	}
}

// A level that does not block, or that limits single models only, counts such a
// call at nothing.
func TestCallsWithNoPriceAtALevelThatDoesNotBlock(t *testing.T) {
	soft := false
	for name, level := range map[string]*tenant.BudgetLevelConfig{
		"throttle": {Limit: 1, Action: tenant.BudgetActionThrottle},
		"warn":     {Limit: 1, Hard: &soft},
		"per model only": {Action: tenant.BudgetActionBlock,
			PerModel: map[string]float64{"in-house": 1}},
	} {
		t.Run(name, func(t *testing.T) {
			p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "daily",
				Keys: map[string]*tenant.BudgetLevelConfig{holdRulesKey: level}}))
			p.SetAdmissionEstimator(stateEstimate(Unpriced))
			if n := passes(p, func() *models.RequestContext { return holdRulesRC("in-house") }); n != 20 {
				t.Errorf("%d calls passed, want 20", n)
			}
			wantSpend(t, p, 0)
		})
	}
}

// A call with no price is booked at every level at the most that a blocking one
// holds it at, and warns once for the model.
func TestACallWithNoPriceIsBookedAtTheMostALevelHolds(t *testing.T) {
	log := captureSlog(t)
	cfg := keyBudget(&tenant.BudgetLevelConfig{Limit: 5})
	cfg.OrgLimit, cfg.HardLimit = 7, true
	p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, cfg))
	p.SetAdmissionEstimator(stateEstimate(Unpriced))
	rc := admit(t, p, holdRulesRC("in-house"))
	wantHeld(t, p, 5, nil)
	settle(p, rc, "")
	if rc.Metadata["budget_unpriced_warning"] != "true" {
		t.Error("the call is not marked")
	}
	if rc.Metadata["cost"] != "" {
		t.Errorf("the guess is recorded as the call's cost: %s", rc.Metadata["cost"])
	}
	wantSpend(t, p, 7)
	wantHeld(t, p, 0, nil)
	if err := refuse(t, p, holdRulesRC("in-house")); err.Code != "org_budget_exceeded" {
		t.Errorf("a spent level answered %s, want org_budget_exceeded", err.Code)
	}
	if n := strings.Count(log.String(), "budget: no pricing for model"); n != 1 {
		t.Errorf("warned %d times for one model under an org budget, want 1", n)
	}
	if !strings.Contains(log.String(), "cost_tracking.custom_pricing") {
		t.Error("the warning does not say how to price the model")
	}
}

// Future AGI credits charge nothing for a call with no price, so it holds nothing.
func TestACallWithNoPriceOnCreditsHoldsNothing(t *testing.T) {
	p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{Limit: 1})))
	p.SetAdmissionEstimator(stateEstimate(Unpriced))
	call := func() *models.RequestContext {
		rc := holdRulesRC("in-house")
		rc.Metadata["billing_mode"] = models.BillingModeManaged
		return rc
	}
	first := admit(t, p, call())
	wantHeld(t, p, 0, nil)
	settle(p, admit(t, p, call()), "")
	settle(p, first, "")
	wantSpend(t, p, 0)
}

// The dearest call is known after its period too: when a new day begins, when the
// budget's period is changed, and when a budget is switched on later. Else the
// first call with no price would close the whole budget again.
func TestTheDearestCallIsKeptOverAPeriod(t *testing.T) {
	limits := func(period string) *tenant.OrgConfig {
		return &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, OrgPeriod: period, HardLimit: true}}
	}
	for name, tc := range map[string]struct {
		before, after *tenant.OrgConfig
		later         time.Duration
	}{
		"a new day":                 {limits("daily"), limits("daily"), 24 * time.Hour},
		"a new month":               {limits("monthly"), limits("monthly"), 31 * 24 * time.Hour},
		"another period":            {limits("monthly"), limits("daily"), time.Hour},
		"a budget switched on late": {&tenant.OrgConfig{}, limits("monthly"), time.Hour},
	} {
		t.Run(name, func(t *testing.T) {
			store := tenant.NewStore()
			store.Set(holdRulesOrg, tc.before)
			p := New(nil, testPricing(), false, store)
			now := time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC)
			p.now = func() time.Time { return now }
			p.SetAdmissionEstimator(fixedEstimate(1))
			settle(p, admit(t, p, holdRulesRC("priced")), "1")
			now = now.Add(tc.later)
			store.Set(holdRulesOrg, tc.after)
			p.SetAdmissionEstimator(stateEstimate(Unpriced))
			for n := range 3 {
				rc := holdRulesRC("in-house")
				if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
					t.Fatalf("call %d is refused: %s", n+1, res.Error.Message)
				}
				settle(p, rc, "")
			}
		})
	}
}

// Two replicas on one Redis let one such call through between them. One that does
// not fit in what is left is refused and closes nothing: a replica that just
// started knows no call's cost, and would book the whole limit for it.
func TestReplicasShareTheHoldOfACallWithNoPrice(t *testing.T) {
	client := crossReplicaRedisClient(t)
	prefix := crossReplicaPrefix(t, client)
	replica := func() *Plugin {
		p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{Limit: 1})))
		p.SetAdmissionEstimator(priceList(map[string]float64{"priced": 0.25}))
		p.SetRedisBudget(redisstate.NewBudgetStore(client, prefix))
		return p
	}
	a, b := replica(), replica()
	first := admit(t, a, holdRulesRC("in-house"))
	refuse(t, b, holdRulesRC("in-house"))
	settle(a, first, "0.25")

	err := refuse(t, b, holdRulesRC("in-house")) // b has seen no call's cost
	if err.Code != "org_budget_exceeded" || !strings.Contains(err.Message, "has no price") {
		t.Errorf("refused with %s: %s", err.Code, err.Message)
	}
	settle(b, admit(t, b, holdRulesRC("priced")), "0.25") // and the budget is open for others
	settle(b, admit(t, b, holdRulesRC("in-house")), "")
	if total, _ := b.getCounterSpendWithRedis(b.getOrgHierarchy(holdRulesOrg).getOrCreateCounter("key", holdRulesKey), holdRulesOrg, "key", holdRulesKey, "daily", b.clock()); total != 0.75 {
		t.Errorf("booked $%v, want $0.75", total)
	}
}

// Once an unpriced call exhausts a blocking budget, later 429 refusals explain
// that unpriced calls were counted conservatively and point to Custom pricing,
// for both unpriced and priced calls, and clear on the next period.
func TestUnpricedExhaustedBudgetRefusalExplainsConservativeCounting(t *testing.T) {
	store := testTenantStore(holdRulesOrg, &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "daily",
		OrgLimit:      50,
		OrgPeriod:     "daily",
		HardLimit:     true,
		Action:        tenant.BudgetActionBlock,
	})
	p := New(nil, testPricing(), false, store)
	now := time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC)
	p.now = func() time.Time { return now }
	p.SetAdmissionEstimator(stateEstimate(Unpriced))

	// First unpriced call closes the $50 blocking org budget.
	settle(p, admit(t, p, holdRulesRC("in-house")), "")

	// Second unpriced call gets 429 explaining the model has no price and
	// pointing to Org config > Budgets > Custom pricing.
	errUnpriced := refuse(t, p, holdRulesRC("in-house"))
	if errUnpriced.Code != "org_budget_exceeded" {
		t.Fatalf("unpriced follow-up code = %s, want org_budget_exceeded", errUnpriced.Code)
	}
	for _, want := range []string{
		"org budget exceeded: spent $50.00 of $50.00 daily limit",
		"this model has no price",
		"Org config > Budgets > Custom pricing",
	} {
		if !strings.Contains(errUnpriced.Message, want) {
			t.Errorf("unpriced refusal %q missing %q", errUnpriced.Message, want)
		}
	}

	// A priced call blocked on the same exhausted budget also explains that
	// unpriced calls contributed conservative spend.
	p.SetAdmissionEstimator(fixedEstimate(0.10))
	errPriced := refuse(t, p, holdRulesRC("priced-model"))
	for _, want := range []string{
		"org budget exceeded: spent $50.00 of $50.00 daily limit",
		"models without a price",
		"Org config > Budgets > Custom pricing",
	} {
		if !strings.Contains(errPriced.Message, want) {
			t.Errorf("priced refusal %q missing %q", errPriced.Message, want)
		}
	}

	// In a new period with only priced spend, no unpriced note is appended.
	now = now.Add(24 * time.Hour)
	settle(p, admit(t, p, holdRulesRC("priced-model")), "50")
	errClean := refuse(t, p, holdRulesRC("priced-model"))
	if strings.Contains(errClean.Message, "no price") || strings.Contains(errClean.Message, "without a price") {
		t.Errorf("priced-only period refusal unexpectedly mentions unpriced calls: %q", errClean.Message)
	}
}
