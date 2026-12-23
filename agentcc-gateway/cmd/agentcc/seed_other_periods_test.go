package main

// A budget may count over another period than the gateway's default one. After
// a restart its spend is read too, and tried again until it is known. Until
// then a blocking budget of that period answers 503 budget_state_unavailable,
// as one of the default period does, and never starts from zero.

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// periodPlane is a control plane that recorded 7 for every org and key it is
// asked about, in each period. A period in down answers 503 until it is removed.
type periodPlane struct {
	*httptest.Server
	mu    sync.Mutex
	down  map[string]bool
	stale map[string]bool // answers with the period before the current one
	asked map[string]int
}

func newPeriodPlane(t *testing.T, down ...string) *periodPlane {
	t.Helper()
	p := &periodPlane{down: map[string]bool{}, stale: map[string]bool{}, asked: map[string]int{}}
	for _, period := range down {
		p.down[period] = true
	}
	p.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		period := r.URL.Query().Get("period")
		p.mu.Lock()
		p.asked[period]++
		down, stale := p.down[period], p.stale[period]
		p.mu.Unlock()
		if down {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		now := time.Now().UTC()
		if stale {
			now = now.AddDate(0, 0, -1)
		}
		orgs := ""
		for i, org := range []string{"daily", "org-default", "monthly", "weekly", "open", "warn", "late"} {
			if i > 0 {
				orgs += ","
			}
			orgs += fmt.Sprintf(`%q:{"total_spend":7,"per_key":{"daily-key":7}}`, org)
		}
		fmt.Fprintf(w, `{"status":true,"result":{"period":%q,"period_start":%q,"orgs":{%s}}}`,
			period, logspool.PeriodStart(period, now).Format(time.RFC3339), orgs)
	}))
	t.Cleanup(p.Close)
	return p
}

func (p *periodPlane) up(period string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	delete(p.down, period)
	delete(p.stale, period)
}

func (p *periodPlane) count(period string) int {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.asked[period]
}

// restartedGateway is a gateway whose first tries of the spend seed are over.
type restartedGateway struct {
	t       *testing.T
	tenants *tenant.Store
	seeder  *spendSeeder
	stop    context.CancelFunc
}

func restartGateway(t *testing.T, plane *periodPlane, budgets config.BudgetsConfig, orgs map[string]*tenant.BudgetsConfig) *restartedGateway {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.ControlPlane.URL = plane.URL
	cfg.Budgets = budgets
	tenants := tenant.NewStore()
	for id, b := range orgs {
		if err := tenants.Set(id, &tenant.OrgConfig{Budgets: b}); err != nil {
			t.Fatal(err)
		}
	}
	plugin, tracker := buildBudgetPlugin(cfg, tenants, nil)
	plugin.RequireSpendSeed()
	ctx, stop := context.WithCancel(context.Background())
	g := &restartedGateway{t: t, tenants: tenants, stop: stop,
		seeder: newSpendSeeder(cfg, tenants, plugin, tracker, nil, nil, nil).stopOn(ctx)}
	g.seeder.run()
	t.Cleanup(func() {
		stop()
		g.seeder.background.Wait()
	})
	return g
}

// call is the refusal code of a call by org with the named key, or "served".
func (g *restartedGateway) call(org, key string) string {
	rc := &models.RequestContext{Model: "gpt-4o", Provider: "openai",
		Metadata: map[string]string{tenant.MetadataKeyOrgID: org, "auth_key_name": key}}
	if err := g.seeder.budgetPlugin.ProcessRequest(context.Background(), rc).Error; err != nil {
		return err.Code
	}
	return "served"
}

func (g *restartedGateway) want(when string, calls map[string]string) {
	g.t.Helper()
	for org, want := range calls {
		if got := g.call(org, ""); got != want {
			g.t.Errorf("%s, a call of org %s: %s, want %s", when, org, got, want)
		}
	}
}

func (g *restartedGateway) wantHold(held bool, reason string) {
	g.t.Helper()
	if h, r := g.seeder.budgetPlugin.SpendSeedHold(); h != held || r != reason {
		g.t.Errorf("SpendSeedHold() = %v %q, want %v %q", h, r, held, reason)
	}
}

func blocking(limit float64, period string) *tenant.BudgetsConfig {
	return &tenant.BudgetsConfig{Enabled: true, OrgLimit: limit, OrgPeriod: period, HardLimit: true}
}

const (
	heldCall  = "budget_state_unavailable"
	spentCall = "org_budget_exceeded"
)

func TestUsedUpDailyBudgetIsHeldAfterARestartUntilItsSpendIsRead(t *testing.T) {
	plane := newPeriodPlane(t, "daily")
	open, warn := blocking(5, "daily"), blocking(5, "daily")
	open.FailMode, warn.HardLimit = "open", false
	orgDefault := blocking(5, "")
	orgDefault.DefaultPeriod = "daily"
	g := restartGateway(t, plane, config.BudgetsConfig{DefaultPeriod: "monthly"}, map[string]*tenant.BudgetsConfig{
		"daily": blocking(5, "daily"), "org-default": orgDefault, "monthly": blocking(50, "monthly"), "open": open, "warn": warn,
	})

	whileDown := map[string]string{"daily": heldCall, "org-default": heldCall, "monthly": "served", "open": "served", "warn": "served"}
	g.want("before the daily spend is read", whileDown)
	g.wantHold(true, "control plane unreachable (daily budgets)")

	// The operator's reseed tries again now, and a failure keeps the hold.
	if !g.seeder.Reseed() {
		t.Fatal("Reseed() = false while daily budgets are held")
	}
	waitFor(t, "a second try", 10*time.Second, func() bool { return plane.count("daily") >= 2 })
	g.want("after a second failure", whileDown)

	plane.up("daily")
	g.seeder.Reseed()
	waitFor(t, "the end of the seed", 10*time.Second, func() bool { return !g.seeder.budgetPlugin.SpendSeeding() })
	g.want("once the daily spend is read", map[string]string{
		"daily": spentCall, "org-default": spentCall, "monthly": "served", "open": spentCall, "warn": "served"})
	g.wantHold(false, "")
	if g.seeder.Reseed() {
		t.Error("Reseed() = true with nothing held")
	}
	if n := plane.count("monthly"); n != 1 {
		t.Errorf("the monthly spend was read %d times, want once", n)
	}
}

func TestAPeriodThatCannotBeReadDoesNotHoldTheOthers(t *testing.T) {
	plane := newPeriodPlane(t, "daily", "total")
	g := restartGateway(t, plane, config.BudgetsConfig{DefaultPeriod: "monthly"}, map[string]*tenant.BudgetsConfig{
		"daily": blocking(5, "daily"), "late": blocking(50, "total"), "weekly": blocking(5, "weekly"),
	})
	g.want("with two of three periods unread", map[string]string{"daily": heldCall, "late": heldCall, "weekly": spentCall})
	g.wantHold(true, "control plane unreachable (daily, total budgets)")

	plane.up("total")
	g.seeder.Reseed()
	waitFor(t, "the total spend", 10*time.Second, func() bool { return g.call("late", "") == "served" })
	g.want("with one period unread", map[string]string{"daily": heldCall, "weekly": spentCall})
}

// The node's own budgets have a level of another period, and the org configs
// arrive after the seed has started.
func TestNodeBudgetAndLateOrgConfigOfAnotherPeriodAreHeldUntilRead(t *testing.T) {
	plane := newPeriodPlane(t, "daily")
	g := restartGateway(t, plane, config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly",
		Keys: map[string]config.BudgetLevelConfig{"daily-key": {Limit: 5, Period: "daily"}}}, nil)
	if got := g.call("", "daily-key"); got != heldCall {
		t.Errorf("a key with a daily budget before its spend is read: %s, want %s", got, heldCall)
	}
	if got := g.call("", "other-key"); got != "served" {
		t.Errorf("a key without a budget: %s, want served", got)
	}

	plane.up("daily")
	g.seeder.Reseed()
	waitFor(t, "the daily spend", 10*time.Second, func() bool { return g.call("", "daily-key") == "budget_exceeded" })
	// The seed still waits for the org configs, but no known budget is held.
	g.wantHold(false, "")

	plane.mu.Lock()
	plane.down["weekly"] = true
	plane.mu.Unlock()
	if err := g.tenants.Set("weekly", &tenant.OrgConfig{Budgets: blocking(5, "weekly")}); err != nil {
		t.Fatal(err)
	}
	g.want("when its config has just arrived", map[string]string{"weekly": heldCall})
	waitFor(t, "the hold in the status", 10*time.Second, func() bool {
		held, reason := g.seeder.budgetPlugin.SpendSeedHold()
		return held && reason == "control plane unreachable (weekly budgets)"
	})
	plane.up("weekly")
	g.seeder.Reseed()
	waitFor(t, "the weekly spend", 10*time.Second, func() bool { return g.call("weekly", "") == spentCall })
}

// A summary of yesterday, as when midnight passes during the read, is not
// today's spend.
func TestSpendOfAnotherDayIsReadAgain(t *testing.T) {
	plane := newPeriodPlane(t)
	plane.stale["daily"] = true
	g := restartGateway(t, plane, config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly",
		Keys: map[string]config.BudgetLevelConfig{"daily-key": {Limit: 5, Period: "daily"}}},
		map[string]*tenant.BudgetsConfig{"daily": blocking(5, "daily")})
	g.want("with yesterday's spend", map[string]string{"daily": heldCall})
	if spend, _ := g.seeder.tracker.GetSpend("key", "daily-key"); spend != 0 {
		t.Errorf("yesterday's spend was counted today: %v", spend)
	}
	plane.up("daily")
	g.seeder.Reseed()
	waitFor(t, "today's spend", 10*time.Second, func() bool { return g.call("daily", "") == spentCall })
}

// A node without budgets of its own ignores its default period: the orgs'
// monthly and daily budgets are both seeded.
func TestDefaultPeriodOfANodeWithoutBudgetsHidesNoSpend(t *testing.T) {
	plane := newPeriodPlane(t)
	g := restartGateway(t, plane, config.BudgetsConfig{Enabled: false, DefaultPeriod: "daily"}, map[string]*tenant.BudgetsConfig{
		"daily": blocking(5, "daily"), "monthly": blocking(5, "monthly"),
	})
	g.want("after the seed", map[string]string{"daily": spentCall, "monthly": spentCall})
}

func TestStoppingTheGatewayEndsTheTriesOfAnotherPeriod(t *testing.T) {
	plane := newPeriodPlane(t, "daily")
	g := restartGateway(t, plane, config.BudgetsConfig{DefaultPeriod: "monthly"}, map[string]*tenant.BudgetsConfig{
		"daily": blocking(5, "daily"),
	})
	g.stop()
	waitClosed(t, "the tries of the daily spend", backgroundDone(g.seeder))
	g.want("after the stop", map[string]string{"daily": heldCall})
}
