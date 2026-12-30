package main

import (
	"context"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const reseedOrg = "5b0f3a52-0c1e-4b7a-9d57-3f1f0a6d2c11"

// reseedPlane is a control plane whose spend summary says reseedOrg has spent
// 7 USD in every period. before runs first for each request, and answers it
// itself when it returns true. A request without token is not from the test's own
// gateway, such as one of a client left over from another test that had the same
// port: it gets a 404 and is not in queries.
type reseedPlane struct {
	*httptest.Server
	token   string
	mu      sync.Mutex
	queries []url.Values
}

func newReseedPlane(t *testing.T, before func(w http.ResponseWriter, q url.Values) bool) *reseedPlane {
	t.Helper()
	p := &reseedPlane{token: fmt.Sprintf("%s-%d", t.Name(), time.Now().UnixNano())}
	p.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+p.token {
			http.NotFound(w, r)
			return
		}
		q := r.URL.Query()
		p.mu.Lock()
		p.queries = append(p.queries, q)
		p.mu.Unlock()
		if before != nil && before(w, q) {
			return
		}
		period := q.Get("period")
		fmt.Fprintf(w, `{"status":true,"result":{"period":%q,"period_start":%q,"orgs":{%q:{"total_spend":7,"per_key":{},"per_user":{},"per_model":{}}}}}`,
			period, logspool.PeriodStart(period, time.Now()).Format(time.RFC3339), reseedOrg)
	}))
	t.Cleanup(p.Close)
	return p
}

// asked is each request so far as "<period>" or "<period> org", in order.
func (p *reseedPlane) asked() []string {
	p.mu.Lock()
	defer p.mu.Unlock()
	var out []string
	for _, q := range p.queries {
		line := q.Get("period")
		if q.Get("org_id") == reseedOrg {
			line += " org"
		}
		if q.Has("page_size") {
			line += " paged"
		}
		out = append(out, line)
	}
	return out
}

type reseedGateway struct {
	t        *testing.T
	tenants  *tenant.Store
	plugin   *budgetplugin.Plugin
	reseeder *orgReseeder
}

func newReseedGateway(t *testing.T, plane *reseedPlane) *reseedGateway {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.ControlPlane.URL = plane.URL
	cfg.ControlPlane.AdminToken = plane.token
	cfg.Budgets = config.BudgetsConfig{Enabled: false, DefaultPeriod: "monthly"}
	tenants := tenant.NewStore()
	plugin, _ := buildBudgetPlugin(cfg, tenants, nil)
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	return &reseedGateway{t: t, tenants: tenants, plugin: plugin, reseeder: newOrgReseeder(ctx, plane.URL, plane.token, plugin)}
}

// setBudget gives the org a 5 USD hard budget over period, as a config push
// does, and fails when the push has to wait for the reseed.
func (g *reseedGateway) setBudget(period string) {
	g.t.Helper()
	g.tenants.Set(reseedOrg, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, OrgPeriod: period, HardLimit: true}})
	start := time.Now()
	g.reseeder.orgChanged(reseedOrg)
	if took := time.Since(start); took > 500*time.Millisecond {
		g.t.Fatalf("the config change waited %s for the reseed", took)
	}
}

// wantAdmitted pins that no call is refused while the spend is not known,
// neither for the budget nor to wait for the read.
func (g *reseedGateway) wantAdmitted() {
	g.t.Helper()
	if err := g.plugin.ProcessRequest(context.Background(), failClosedRequest(reseedOrg)).Error; err != nil {
		g.t.Fatalf("a call before the spend was read: %d %s, want it admitted", err.Status, err.Code)
	}
}

func (g *reseedGateway) blocked() bool {
	err := g.plugin.ProcessRequest(context.Background(), failClosedRequest(reseedOrg)).Error
	return err != nil && err.Code == "org_budget_exceeded"
}

func (g *reseedGateway) idle() bool {
	g.reseeder.mu.Lock()
	defer g.reseeder.mu.Unlock()
	return len(g.reseeder.running) == 0
}

func wantAsked(t *testing.T, plane *reseedPlane, want ...string) {
	t.Helper()
	if got := plane.asked(); strings.Join(got, ", ") != strings.Join(want, ", ") {
		t.Fatalf("spend summary requests %q, want %q", got, want)
	}
}

func TestOrgReseedAsksForTheChangedOrgOnly(t *testing.T) {
	plane := newReseedPlane(t, nil)
	g := newReseedGateway(t, plane)
	g.setBudget("monthly")
	waitFor(t, "the reseed", 2*time.Second, g.idle)
	wantAsked(t, plane, "monthly org")
	if !g.blocked() {
		t.Fatal("a budget below the recorded spend admits a call after the reseed")
	}
}

func TestOrgReseedFallsBackOnceForAControlPlaneWithoutOrgID(t *testing.T) {
	plane := newReseedPlane(t, func(w http.ResponseWriter, q url.Values) bool {
		if !q.Has("org_id") {
			return false
		}
		http.Error(w, `{"org_id":["Unknown field."]}`, http.StatusBadRequest)
		return true
	})
	g := newReseedGateway(t, plane)
	g.setBudget("monthly")
	waitFor(t, "the reseed", 2*time.Second, g.idle)
	wantAsked(t, plane, "monthly org", "monthly paged")
	if !g.blocked() {
		t.Fatal("a budget below the recorded spend admits a call after the fallback")
	}
}

// An org with millions of logs takes longer than five seconds to add up.
func TestOrgReseedUsesASlowAnswer(t *testing.T) {
	plane := newReseedPlane(t, func(http.ResponseWriter, url.Values) bool {
		time.Sleep(5500 * time.Millisecond)
		return false
	})
	g := newReseedGateway(t, plane)
	g.setBudget("monthly")
	g.wantAdmitted()
	waitFor(t, "the slow answer to reach the budget", 9*time.Second, g.blocked)
	wantAsked(t, plane, "monthly org")
}

func TestOrgReseedRetriesOnlyThePeriodThatFailed(t *testing.T) {
	var failures atomic.Int32
	plane := newReseedPlane(t, func(w http.ResponseWriter, q url.Values) bool {
		if q.Get("period") != "daily" || failures.Add(1) > 1 {
			return false
		}
		http.Error(w, "down", http.StatusServiceUnavailable)
		return true
	})
	g := newReseedGateway(t, plane)
	g.tenants.Set(reseedOrg, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, OrgPeriod: "daily", HardLimit: true,
		Keys: map[string]*tenant.BudgetLevelConfig{"k": {Limit: 5, Period: "monthly"}}}})
	g.reseeder.orgChanged(reseedOrg)
	waitFor(t, "the first pass", 2*time.Second, func() bool { return len(plane.asked()) == 2 })
	g.wantAdmitted()
	waitFor(t, "the retry to reach the budget", 5*time.Second, g.blocked)
	waitFor(t, "the end of the run", 2*time.Second, g.idle)
	wantAsked(t, plane, "daily org", "monthly org", "daily org")
}

// A failed read leaves the counters as they are: a budget the gateway knows is
// spent keeps refusing.
func TestOrgReseedFailureKeepsWhatTheGatewayCounted(t *testing.T) {
	plane := newReseedPlane(t, func(w http.ResponseWriter, _ url.Values) bool {
		http.Error(w, "down", http.StatusServiceUnavailable)
		return true
	})
	g := newReseedGateway(t, plane)
	g.plugin.SeedOrgSpend(reseedOrg, budgetplugin.OrgSpendSummary{TotalSpend: 6})
	g.setBudget("monthly")
	// The second read starts after the first has failed.
	waitFor(t, "the second read", 5*time.Second, func() bool { return len(plane.asked()) == 2 })
	if !g.blocked() {
		t.Fatal("a failed read forgot the spend the gateway had counted")
	}
}

func TestOrgReseedReadsAgainAfterAChangeDuringARead(t *testing.T) {
	release := make(chan struct{})
	var open sync.Once
	plane := newReseedPlane(t, func(http.ResponseWriter, url.Values) bool { <-release; return false })
	t.Cleanup(func() { open.Do(func() { close(release) }) })
	g := newReseedGateway(t, plane)
	g.setBudget("daily")
	waitFor(t, "the first read", 2*time.Second, func() bool { return len(plane.asked()) == 1 })
	g.setBudget("monthly")
	g.setBudget("monthly")
	time.Sleep(50 * time.Millisecond)
	wantAsked(t, plane, "daily org")
	open.Do(func() { close(release) })
	waitFor(t, "the run for the newest config", 2*time.Second, g.idle)
	wantAsked(t, plane, "daily org", "monthly org")
	if !g.blocked() {
		t.Fatal("the budget of the newest config does not count the recorded spend")
	}
}

func TestOrgReseedBoundsItsReadsAndStopsAtShutdown(t *testing.T) {
	release := make(chan struct{})
	plane := newReseedPlane(t, func(http.ResponseWriter, url.Values) bool { <-release; return false })
	t.Cleanup(func() { close(release) })
	g := newReseedGateway(t, plane)
	ctx, shutdown := context.WithCancel(context.Background())
	g.reseeder.ctx = ctx
	for i := range 3 * orgReseedReads {
		orgID := fmt.Sprintf("org-%d", i)
		g.tenants.Set(orgID, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, HardLimit: true}})
		g.reseeder.orgChanged(orgID)
	}
	waitFor(t, "the first reads", 2*time.Second, func() bool { return len(plane.asked()) == orgReseedReads })
	time.Sleep(100 * time.Millisecond)
	if n := len(plane.asked()); n != orgReseedReads {
		t.Fatalf("%d reads in flight, want at most %d", n, orgReseedReads)
	}
	shutdown()
	waitFor(t, "every run to end at shutdown", 2*time.Second, g.idle)
}

func TestOrgReseedStopsWhenTheOrgHasNoBudgetLeft(t *testing.T) {
	budgetsOff := func(g *reseedGateway) {
		g.tenants.Set(reseedOrg, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: false, OrgLimit: 5}})
	}
	for name, change := range map[string]func(*reseedGateway){
		"config removed": func(g *reseedGateway) { g.tenants.Delete(reseedOrg); g.reseeder.orgChanged(reseedOrg) },
		"budgets off":    func(g *reseedGateway) { budgetsOff(g); g.reseeder.orgChanged(reseedOrg) },
		"no notice":      budgetsOff,
	} {
		t.Run(name, func(t *testing.T) {
			plane := newReseedPlane(t, func(w http.ResponseWriter, _ url.Values) bool {
				http.Error(w, "down", http.StatusServiceUnavailable)
				return true
			})
			g := newReseedGateway(t, plane)
			g.setBudget("monthly")
			waitFor(t, "the failed read", 2*time.Second, func() bool { return len(plane.asked()) == 1 })
			change(g)
			waitFor(t, "the end of the retries", 4*time.Second, g.idle)
			wantAsked(t, plane, "monthly org")
		})
	}
}

// Any failure is tried again with growing waits, and is logged once for as long
// as it stays the same.
func TestOrgReseedRetriesSlowlyAndLogsAFailureOnce(t *testing.T) {
	logs := &msgCapture{}
	prev := slog.Default()
	slog.SetDefault(slog.New(logs))
	t.Cleanup(func() { slog.SetDefault(prev) })

	planes := map[int]*reseedPlane{}
	for _, status := range []int{401, 403, 404, 429, 503} {
		planes[status] = newReseedPlane(t, func(w http.ResponseWriter, _ url.Values) bool {
			http.Error(w, "no", status)
			return true
		})
		newReseedGateway(t, planes[status]).setBudget("monthly")
	}
	// Tries after 0, 2 and 5 seconds; the next is after 9.5.
	time.Sleep(7 * time.Second)
	for status, plane := range planes {
		if n := len(plane.asked()); n != 3 {
			t.Errorf("%d reads in 7 seconds of a %d, want 3", n, status)
		}
	}
	if n := logs.count("WARN org budget reseed failed"); n != len(planes) {
		t.Errorf("%d warnings for %d organizations that each failed the same way, want one each", n, len(planes))
	}
}

// A control plane without org_id can only be asked for every org. That read is
// bounded and not repeated.
func TestOrgReseedDoesNotRepeatTheReadOfEveryOrg(t *testing.T) {
	release := make(chan struct{})
	plane := newReseedPlane(t, func(w http.ResponseWriter, q url.Values) bool {
		if q.Has("org_id") {
			http.Error(w, `{"org_id":["Unknown field."]}`, http.StatusBadRequest)
			return true
		}
		<-release
		return false
	})
	t.Cleanup(func() { close(release) })
	g := newReseedGateway(t, plane)
	g.setBudget("monthly")
	waitFor(t, "the end of the run", 7*time.Second, g.idle)
	wantAsked(t, plane, "monthly org", "monthly paged")
	g.wantAdmitted()
}

// The recorded spend is a floor: it neither lowers what the gateway counted
// during the read nor is added to it.
func TestOrgReseedLateAnswerIsAFloor(t *testing.T) {
	for _, tc := range []struct{ counted, remaining string }{{"9", "11.00"}, {"2", "13.00"}} {
		t.Run(tc.counted, func(t *testing.T) {
			release := make(chan struct{})
			var open sync.Once
			plane := newReseedPlane(t, func(http.ResponseWriter, url.Values) bool { <-release; return false })
			t.Cleanup(func() { open.Do(func() { close(release) }) })
			g := newReseedGateway(t, plane)
			g.tenants.Set(reseedOrg, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 20, HardLimit: true}})
			g.reseeder.orgChanged(reseedOrg)
			waitFor(t, "the read", 2*time.Second, func() bool { return len(plane.asked()) == 1 })
			call := failClosedRequest(reseedOrg)
			call.Metadata["cost"] = tc.counted
			g.plugin.ProcessResponse(context.Background(), call)
			open.Do(func() { close(release) })
			waitFor(t, "the end of the run", 2*time.Second, g.idle)
			after := failClosedRequest(reseedOrg)
			if err := g.plugin.ProcessRequest(context.Background(), after).Error; err != nil {
				t.Fatalf("a call within the budget: %d %s", err.Status, err.Code)
			}
			if got := after.Metadata["org_budget_remaining"]; got != tc.remaining {
				t.Fatalf("%s USD left of 20 after 7 recorded and %s counted during the read, want %s", got, tc.counted, tc.remaining)
			}
		})
	}
}
