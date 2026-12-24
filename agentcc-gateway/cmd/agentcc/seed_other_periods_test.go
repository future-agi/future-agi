package main

// A budget may count over another period than the gateway's default one. After
// a restart its spend is read too, and tried again until it is known. Until
// then a blocking budget of that period answers 503 budget_state_unavailable,
// as one of the default period does, and never starts from zero.

import (
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// periodPlane is a control plane. It recorded, in each period, what spent says
// for an org, and as much for the key "daily-key"; 7 for each org that a
// restarted gateway starts with. The read of all orgs goes by the period's name
// in its maps, that of one org by "<period> <org>".
type periodPlane struct {
	*httptest.Server
	mu     sync.Mutex
	spent  map[string]float64
	down   map[string]bool // answers 503
	hangs  map[string]bool // does not answer
	stale  map[string]bool // answers with the period before the current one
	takes  time.Duration   // how long each read takes
	asked  map[string]int
	listed map[string]*tenant.OrgConfig // the org configs; nil answers 503
	// past is spend of requests that started a while ago; that in spent started
	// just now. A read that asks for a part of a period names it, as in
	// "total [2025-01,2025-02)", and gets the status that part returns, if any.
	past []pastCall
	part func(read, part string) int
	// during runs in the nth read, and what it returns once the spend of that
	// read is added up.
	during func(read string, n int) func()
	closed chan struct{}
}

type pastCall struct {
	org     string
	started time.Time
	spent   float64
}

func newPeriodPlane(t *testing.T, down ...string) *periodPlane {
	t.Helper()
	p := &periodPlane{spent: map[string]float64{}, down: map[string]bool{}, hangs: map[string]bool{}, stale: map[string]bool{},
		asked: map[string]int{}, listed: map[string]*tenant.OrgConfig{}, closed: make(chan struct{})}
	for _, read := range down {
		p.down[read] = true
	}
	p.Server = httptest.NewServer(http.HandlerFunc(p.answer))
	t.Cleanup(func() { close(p.closed); p.Close() })
	return p
}

func (p *periodPlane) answer(w http.ResponseWriter, r *http.Request) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if strings.Contains(r.URL.Path, "/org-configs/") {
		if p.listed == nil {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"status": true, "result": p.listed})
		return
	}
	q := r.URL.Query()
	period, only := q.Get("period"), q.Get("org_id")
	read := strings.TrimSpace(period + " " + only)
	p.asked[read]++
	if p.takes > 0 {
		p.mu.Unlock()
		time.Sleep(p.takes)
		p.mu.Lock()
	}
	down := p.down[read]
	since, _ := time.Parse(time.RFC3339, q.Get("since"))
	until, _ := time.Parse(time.RFC3339, q.Get("until"))
	if p.part != nil {
		part := "[" + q.Get("since") + "," + q.Get("until") + ")"
		if part == "[,)" {
			part = ""
		}
		if status := p.part(read, part); status != 0 {
			w.WriteHeader(status)
			return
		}
	}
	added := func() {}
	if p.during != nil {
		if f := p.during(read, p.asked[read]); f != nil {
			added = f
		}
	}
	if p.hangs[read] {
		p.mu.Unlock()
		select {
		case <-r.Context().Done():
		case <-p.closed:
		}
		p.mu.Lock()
		return
	}
	if down {
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}
	start := logspool.PeriodStart(period, time.Now())
	if p.stale[read] {
		start = logspool.PeriodStart(period, start.Add(-time.Hour))
	}
	orgs := map[string]tenant.OrgSpendSummary{}
	count := func(org string, started time.Time, spent float64) {
		if spent > 0 && (only == "" || only == org) && !started.Before(start) && !started.Before(since) && (until.IsZero() || started.Before(until)) {
			spent += orgs[org].TotalSpend
			orgs[org] = tenant.OrgSpendSummary{TotalSpend: spent, PerKey: map[string]float64{"daily-key": spent}}
		}
	}
	for org, spent := range p.spent {
		count(org, time.Now(), spent)
	}
	for _, c := range p.past {
		count(c.org, c.started, c.spent)
	}
	added()
	result := map[string]any{"period": period, "period_start": start.Format(time.RFC3339), "orgs": orgs}
	for _, name := range []string{"since", "until"} {
		if q.Has(name) {
			result[name] = q.Get(name)
		}
	}
	_ = json.NewEncoder(w).Encode(map[string]any{"status": true, "result": result})
}

// set changes the control plane.
func (p *periodPlane) set(change func()) {
	p.mu.Lock()
	defer p.mu.Unlock()
	change()
}

func (p *periodPlane) up(read string) {
	p.set(func() { delete(p.down, read); delete(p.stale, read) })
}

func (p *periodPlane) count(read string) int {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.asked[read]
}

// restartedGateway is a gateway whose first tries of the spend seed are over.
type restartedGateway struct {
	t       *testing.T
	plane   *periodPlane
	tenants *tenant.Store
	seeder  *spendSeeder
	// orgs reads the spend of an org whose settings changed.
	orgs *orgReseeder
	stop context.CancelFunc
}

// gatewayRedis is what a gateway keeps in Redis; the zero value has none.
type gatewayRedis struct {
	counters *redisstate.BudgetStore
	logs     *logspool.Store
}

// bootGateway starts a gateway with the settings of orgs: all there are when
// the control plane lists them, else the first ones it was sent.
func bootGateway(t *testing.T, plane *periodPlane, redis gatewayRedis, budgets config.BudgetsConfig, orgs map[string]*tenant.BudgetsConfig) *restartedGateway {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.ControlPlane.URL = plane.URL
	cfg.Budgets = budgets
	g := &restartedGateway{t: t, plane: plane, tenants: tenant.NewStore()}
	plane.set(func() {
		for org, b := range orgs {
			if _, known := plane.spent[org]; !known {
				plane.spent[org] = 7
			}
			if plane.listed != nil {
				plane.listed[org] = &tenant.OrgConfig{Budgets: b}
			}
		}
	})
	if !g.load() {
		for org, b := range orgs {
			g.push(org, b)
		}
	}
	plugin, tracker := buildBudgetPlugin(cfg, g.tenants, redis.counters)
	plugin.RequireSpendSeed()
	ctx, stop := context.WithCancel(context.Background())
	g.stop = stop
	g.seeder = newSpendSeeder(cfg, g.tenants, plugin, tracker, redis.counters, redis.logs, seedSpoolKey).stopOn(ctx)
	g.orgs = newOrgReseeder(ctx, plane.URL, "", plugin)
	g.orgs.waiting = g.seeder.waiting
	t.Cleanup(func() {
		stop()
		g.seeder.background.Wait()
	})
	return g
}

func restartGateway(t *testing.T, plane *periodPlane, budgets config.BudgetsConfig, orgs map[string]*tenant.BudgetsConfig) *restartedGateway {
	t.Helper()
	g := bootGateway(t, plane, gatewayRedis{}, budgets, orgs)
	g.seeder.run()
	return g
}

// load loads the control plane's full list of org configs, if it answers.
func (g *restartedGateway) load() bool {
	return tenant.SyncFromControlPlane(context.Background(), g.plane.URL, "", g.tenants) == nil
}

// push gives one org its settings.
func (g *restartedGateway) push(org string, budgets *tenant.BudgetsConfig) {
	g.t.Helper()
	if err := g.tenants.Set(org, &tenant.OrgConfig{Budgets: budgets}); err != nil {
		g.t.Fatal(err)
	}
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

// waitForCall waits until a call of org is answered so.
func (g *restartedGateway) waitForCall(org, want string) {
	g.t.Helper()
	waitFor(g.t, "a call of org "+org+" to be "+want, 10*time.Second, func() bool { return g.call(org, "") == want })
}

func (g *restartedGateway) wantHold(held bool, reason string) {
	g.t.Helper()
	if h, r := g.seeder.budgetPlugin.SpendSeedHold(); h != held || r != reason {
		g.t.Errorf("SpendSeedHold() = %v %q, want %v %q", h, r, held, reason)
	}
}

func (g *restartedGateway) waitForTheEnd() {
	g.t.Helper()
	waitFor(g.t, "the end of the seed", 10*time.Second, func() bool { return !g.seeder.budgetPlugin.SpendSeeding() })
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
	g.waitForTheEnd()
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

// Nobody triggers anything: the gateway tries again by itself.
func TestAPeriodWhoseReadFailsTwiceIsReadByTheThirdTry(t *testing.T) {
	plane := newPeriodPlane(t, "daily")
	g := restartGateway(t, plane, config.BudgetsConfig{DefaultPeriod: "monthly"}, map[string]*tenant.BudgetsConfig{
		"daily": blocking(5, "daily"),
	})
	waitFor(t, "the second try", 10*time.Second, func() bool { return plane.count("daily") == 2 })
	g.want("after two failures", map[string]string{"daily": heldCall})
	plane.up("daily")
	g.waitForCall("daily", spentCall)
	g.waitForTheEnd()
	if n := plane.count("daily"); n != 3 {
		t.Errorf("the daily spend was read %d times, want 3", n)
	}
}

func TestAPeriodThatCannotBeReadDoesNotHoldTheOthers(t *testing.T) {
	plane := newPeriodPlane(t, "daily", "total")
	g := restartGateway(t, plane, config.BudgetsConfig{DefaultPeriod: "monthly"}, map[string]*tenant.BudgetsConfig{
		"daily": blocking(5, "daily"), "total": blocking(50, "total"), "weekly": blocking(5, "weekly"), "monthly": blocking(50, "monthly"),
	})
	g.want("with two of four periods unread", map[string]string{"daily": heldCall, "total": heldCall, "weekly": spentCall, "monthly": "served"})
	g.wantHold(true, "control plane unreachable (daily, total budgets)")

	plane.up("total")
	g.seeder.Reseed()
	g.waitForCall("total", "served")
	// The daily read never works.
	waitFor(t, "more tries", 10*time.Second, func() bool { return plane.count("daily") >= 3 })
	g.want("with one period unread", map[string]string{"daily": heldCall, "weekly": spentCall, "monthly": "served"})
	g.wantHold(true, "control plane unreachable (daily budgets)")
}

func TestAHangingReadDelaysNoOtherPeriod(t *testing.T) {
	for _, hanging := range []string{"monthly", "daily"} {
		t.Run(hanging, func(t *testing.T) {
			plane := newPeriodPlane(t)
			plane.hangs[hanging] = true
			g := bootGateway(t, plane, gatewayRedis{}, config.BudgetsConfig{DefaultPeriod: "monthly"}, map[string]*tenant.BudgetsConfig{
				"weekly": blocking(5, "weekly"), "total": blocking(50, "total"), hanging: blocking(50, hanging),
			})
			done := make(chan struct{})
			go func() { g.seeder.run(); close(done) }()
			t.Cleanup(func() { g.stop(); waitClosed(t, "the seed", done) })
			g.waitForCall("weekly", spentCall)
			g.waitForCall("total", "served")
			g.want("while the "+hanging+" read hangs", map[string]string{hanging: heldCall})
		})
	}
}

// All orgs' daily spend cannot be read, that of one org can.
func TestAnOrgsOwnReadEndsTheHoldForItAlone(t *testing.T) {
	plane := newPeriodPlane(t, "daily", "weekly", "daily other")
	plane.spent["room"], plane.spent["nothing"] = 1, 0
	room := blocking(5, "daily")
	room.Teams = map[string]*tenant.BudgetLevelConfig{"eng": {Limit: 5, Period: "weekly"}}
	plane.down["weekly room"] = true
	orgs := map[string]*tenant.BudgetsConfig{
		"room": room, "nothing": blocking(5, "daily"), "used-up": blocking(5, "daily"), "other": blocking(5, "daily"),
	}
	g := restartGateway(t, plane, config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly",
		Keys: map[string]config.BudgetLevelConfig{"daily-key": {Limit: 50, Period: "daily"}}}, orgs)
	g.want("before any read", map[string]string{"room": heldCall, "nothing": heldCall, "used-up": heldCall, "other": heldCall})
	for org := range orgs {
		g.orgs.orgChanged(org)
	}
	g.waitForCall("room", "served")
	g.waitForCall("nothing", "served")
	g.waitForCall("used-up", spentCall)
	g.want("whose own read fails too", map[string]string{"other": heldCall})
	if got := g.call("room", "daily-key"); got != heldCall {
		t.Errorf("a node budget, which counts all orgs: %s, want %s", got, heldCall)
	}
	rc := &models.RequestContext{Model: "gpt-4o", Provider: "openai", Metadata: map[string]string{tenant.MetadataKeyOrgID: "room", "key_team": "eng"}}
	if err := g.seeder.budgetPlugin.ProcessRequest(context.Background(), rc).Error; err == nil || err.Code != heldCall {
		t.Errorf("a budget of the same org over a period that is not read: %v, want %s", err, heldCall)
	}

	// The read of all orgs ends the hold for the rest.
	plane.up("daily")
	g.seeder.Reseed()
	g.waitForCall("other", spentCall)
	if got := g.call("room", "daily-key"); got != "served" {
		t.Errorf("the node budget once all orgs are read: %s, want served", got)
	}
}

// With each org's own daily spend read, that of all orgs is not needed.
func TestTheSeedEndsWhenEachOrgWasReadOnItsOwn(t *testing.T) {
	plane := newPeriodPlane(t, "daily")
	g := restartGateway(t, plane, config.BudgetsConfig{DefaultPeriod: "monthly"}, map[string]*tenant.BudgetsConfig{"daily": blocking(5, "daily")})
	g.wantHold(true, "control plane unreachable (daily budgets)")
	g.orgs.orgChanged("daily")
	g.waitForTheEnd()
	g.wantHold(false, "")
	g.want("after the seed", map[string]string{"daily": spentCall})
}

// The settings of one org are there at the start, those of another, with a
// used-up daily budget, come later: it must not be served from zero, whether the
// gateway has budgets of its own or not.
func TestLateOrgWithABudgetOfAnotherPeriodIsHeldUntilItsSpendIsRead(t *testing.T) {
	for name, node := range map[string]bool{"org budgets only": false, "node budgets on": true} {
		t.Run(name, func(t *testing.T) {
			plane := newPeriodPlane(t, "daily", "daily late")
			plane.listed = nil
			plane.spent["late"] = 7
			g := restartGateway(t, plane, config.BudgetsConfig{Enabled: node, DefaultPeriod: "monthly"},
				map[string]*tenant.BudgetsConfig{"monthly": blocking(50, "monthly")})
			g.push("late", blocking(5, "daily"))
			g.orgs.orgChanged("late")
			got := map[string]int{}
			for range 30 {
				got[g.call("late", "")]++
				time.Sleep(100 * time.Millisecond)
			}
			if got[heldCall] != 30 {
				t.Errorf("30 calls in 3 s while the daily spend (7 of 5) cannot be read: %v, want all held", got)
			}
			plane.up("daily")
			g.seeder.Reseed()
			g.waitForCall("late", spentCall)
		})
	}
}

// Settings can come at any time before the full list of them is loaded.
func TestTheSeedDoesNotEndBeforeTheFullListOfSettings(t *testing.T) {
	plane := newPeriodPlane(t)
	plane.listed = nil
	g := restartGateway(t, plane, config.BudgetsConfig{DefaultPeriod: "monthly"}, map[string]*tenant.BudgetsConfig{"monthly": blocking(5, "monthly")})
	g.want("once its period is read", map[string]string{"monthly": spentCall})
	time.Sleep(3 * lateOrgConfigPoll)
	if !g.seeder.budgetPlugin.SpendSeeding() {
		t.Fatal("the seed ended although the settings of other orgs may still come")
	}
	g.wantHold(false, "")

	plane.set(func() {
		plane.down["weekly"] = true
		plane.spent["weekly"] = 7
		plane.listed = map[string]*tenant.OrgConfig{"monthly": {Budgets: blocking(5, "monthly")}, "weekly": {Budgets: blocking(5, "weekly")}}
	})
	if !g.load() {
		t.Fatal("the settings did not load")
	}
	g.want("when the full list has just come", map[string]string{"weekly": heldCall})
	waitFor(t, "the hold in the status", 10*time.Second, func() bool {
		held, reason := g.seeder.budgetPlugin.SpendSeedHold()
		return held && reason == "control plane unreachable (weekly budgets)"
	})
	plane.up("weekly")
	g.seeder.Reseed()
	g.waitForCall("weekly", spentCall)
	g.waitForTheEnd()
}

// The node's own budgets have a level of another period.
func TestNodeBudgetOfAnotherPeriodIsHeldUntilRead(t *testing.T) {
	plane := newPeriodPlane(t, "daily")
	plane.spent["any"] = 7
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
}

// A summary of the day before, as when midnight passes during the read, is not
// today's spend.
func TestSpendOfThePeriodBeforeIsReadAgain(t *testing.T) {
	for _, tc := range []struct {
		name, first, period string
		node                bool
	}{
		{"default period, org budgets only", "monthly", "monthly", false},
		{"default period, node budgets on", "monthly", "monthly", true},
		{"daily default period", "daily", "daily", true},
		{"another period", "monthly", "daily", false},
		{"another period, node budgets on", "monthly", "daily", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			plane := newPeriodPlane(t)
			plane.stale[tc.period] = true
			budgets := config.BudgetsConfig{Enabled: tc.node, DefaultPeriod: tc.first,
				Keys: map[string]config.BudgetLevelConfig{"daily-key": {Limit: 5, Period: tc.period}}}
			g := bootGateway(t, plane, gatewayRedis{}, budgets, map[string]*tenant.BudgetsConfig{"org": blocking(5, tc.period)})
			done := make(chan struct{})
			go func() { g.seeder.run(); close(done) }()
			t.Cleanup(func() { g.stop(); waitClosed(t, "the seed", done) })
			waitFor(t, "the reason in the status", 10*time.Second, func() bool {
				held, reason := g.seeder.budgetPlugin.SpendSeedHold()
				return held && strings.HasPrefix(reason, "summary of another period")
			})
			g.want("with the spend of the period before", map[string]string{"org": heldCall})
			if tc.node {
				if spend, _ := g.seeder.tracker.GetSpend("key", "daily-key"); spend != 0 {
					t.Errorf("the period before was counted in this one: %v", spend)
				}
			}
			// Nothing is spent in the period that has just begun.
			plane.set(func() { plane.spent["org"] = 0; delete(plane.stale, tc.period) })
			g.seeder.Reseed()
			g.waitForCall("org", "served")
		})
	}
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

// No call waits for a period that only budgets that warn count over, so its
// failed read is neither reported as a hold nor logged as an error.
func TestAPeriodOfBudgetsThatOnlyWarnIsNotReportedAsHeld(t *testing.T) {
	capture := &seedLogCapture{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(capture, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })
	plane := newPeriodPlane(t, "daily")
	warn, open := blocking(5, "daily"), blocking(5, "daily")
	warn.HardLimit, open.FailMode = false, "open"
	g := restartGateway(t, plane, config.BudgetsConfig{DefaultPeriod: "monthly"},
		map[string]*tenant.BudgetsConfig{"warn": warn, "open": open, "monthly": blocking(50, "monthly")})
	waitFor(t, "a second try", 10*time.Second, func() bool { return plane.count("daily") >= 2 })
	g.wantHold(false, "")
	for _, line := range capture.snapshot() {
		if line["level"] == "ERROR" {
			t.Errorf("a period that holds no call is logged as an error: %v", line)
		}
	}

	g.push("daily", blocking(5, "daily"))
	g.wantHold(true, "control plane unreachable (daily budgets)")
	capture.await(t, "the error once a call can be held", 20*time.Second, isSeedError("control plane unreachable; daily budgets fail closed"))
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
