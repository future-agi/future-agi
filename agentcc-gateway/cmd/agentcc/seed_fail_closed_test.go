package main

// OME-1159: a gateway that starts before the control plane answers must not
// admit a call against an org budget it has not seeded yet. After the
// gateway's Redis moved to an empty store, an exhausted monthly org budget
// admitted again because the spend seed gave up ("counters start at zero").
// Until the seed has succeeded, a call held to an org budget level is refused
// 503 budget_state_unavailable; once seeded it is checked against the seeded
// spend (429 org_budget_exceeded); a call with no budget is served throughout.

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	failClosedOrg      = "org-seed-fail-closed"
	failClosedFreeOrg  = "org-seed-fail-closed-no-budget"
	failClosedOrgSpent = 6.0 // the control plane's recorded spend, over the $5 limit
)

// refusingControlPlane refuses the spend summary (connection-level: 503) the
// first refusals times, then answers it. served counts the summaries answered
// and asked counts every request.
func refusingControlPlane(t *testing.T, refusals int64) (url string, asked, served *atomic.Int64) {
	t.Helper()
	asked, served = new(atomic.Int64), new(atomic.Int64)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if asked.Add(1) <= refusals {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		fmt.Fprintf(w, `{"status":true,"result":{"period":"monthly","period_start":%q,"orgs":{%q:{"total_spend":%v,"per_key":{},"per_user":{},"per_model":{},"per_team":{},"per_tag":{}}}}}`,
			logspool.PeriodStart("monthly", time.Now()).Format(time.RFC3339), failClosedOrg, failClosedOrgSpent)
		served.Add(1)
	}))
	t.Cleanup(srv.Close)
	return srv.URL, asked, served
}

func failClosedRequest(org string) *models.RequestContext {
	return &models.RequestContext{Model: "gpt-4o", Provider: "openai",
		Metadata: map[string]string{tenant.MetadataKeyOrgID: org}}
}

// failClosedSetup is the Standalone shape: org budgets only (no node budgets,
// no Redis), the org's $5 monthly org budget already over by the recorded $6.
func failClosedSetup(t *testing.T, refusals int64) (*config.Config, *tenant.Store, func(*models.RequestContext) *models.APIError, *atomic.Int64, *atomic.Int64) {
	t.Helper()
	url, asked, served := refusingControlPlane(t, refusals)
	cfg := config.DefaultConfig()
	cfg.ControlPlane.URL = url
	cfg.Budgets = config.BudgetsConfig{Enabled: false, DefaultPeriod: "monthly"}
	tenants := tenant.NewStore()
	tenants.Set(failClosedOrg, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, HardLimit: true}})
	tenants.Set(failClosedFreeOrg, &tenant.OrgConfig{})
	plugin, tracker := buildBudgetPlugin(cfg, tenants, nil)
	if plugin == nil {
		t.Fatal("no budget plugin for an org with budgets")
	}
	go seedBudgetSpend(cfg, tenants, plugin, tracker, nil, nil, nil)
	check := func(rc *models.RequestContext) *models.APIError {
		return plugin.ProcessRequest(context.Background(), rc).Error
	}
	return cfg, tenants, check, asked, served
}

func waitFor(t *testing.T, what string, within time.Duration, cond func() bool) {
	t.Helper()
	for deadline := time.Now().Add(within); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
		if cond() {
			return
		}
	}
	t.Fatalf("%s: not within %s", what, within)
}

func TestOME1159UnseededOrgBudgetFailsClosedUntilTheSeedSucceeds(t *testing.T) {
	_, _, check, asked, served := failClosedSetup(t, 2)

	// The seed is running and the control plane has refused it.
	waitFor(t, "the seed's first attempt", 5*time.Second, func() bool { return asked.Load() >= 1 })
	if served.Load() != 0 {
		t.Fatal("the control plane answered before it was meant to")
	}
	err := check(failClosedRequest(failClosedOrg))
	if err == nil {
		t.Fatal("an org budget not yet seeded admitted a call: an exhausted org budget admits again after a restart before the control plane answers (want 503 budget_state_unavailable)")
	}
	if err.Status != http.StatusServiceUnavailable || err.Code != "budget_state_unavailable" {
		t.Fatalf("before the seed: %d %s %q, want 503 budget_state_unavailable", err.Status, err.Code, err.Message)
	}
	if free := check(failClosedRequest(failClosedFreeOrg)); free != nil {
		t.Fatalf("an org with no budget was refused while the seed retries: %d %s", free.Status, free.Code)
	}

	// The control plane answers: the seeded $6 is over the $5 org budget.
	waitFor(t, "the seeded org budget refusing 429 org_budget_exceeded", 20*time.Second, func() bool {
		e := check(failClosedRequest(failClosedOrg))
		return e != nil && e.Code == "org_budget_exceeded"
	})
	if served.Load() == 0 {
		t.Fatal("refused as over budget before the control plane answered")
	}
	if free := check(failClosedRequest(failClosedFreeOrg)); free != nil {
		t.Fatalf("an org with no budget was refused after the seed: %d %s", free.Status, free.Code)
	}
}

// The seed must not give up: a control plane down for longer than the old
// five attempts (about 17 s) is still read once it answers, and the org
// budget fails closed until then instead of starting from zero.
func TestOME1159SeedKeepsRetryingPastTheOldAttemptCap(t *testing.T) {
	if testing.Short() {
		t.Skip("waits out more than five seed attempts")
	}
	_, _, check, asked, served := failClosedSetup(t, 6)
	waitFor(t, "six refused seed attempts", 60*time.Second, func() bool { return asked.Load() >= 6 })
	if served.Load() != 0 {
		t.Fatal("the control plane answered before it was meant to")
	}
	if err := check(failClosedRequest(failClosedOrg)); err == nil || err.Code != "budget_state_unavailable" {
		t.Fatalf("after six refused seed attempts the org budget = %v, want 503 budget_state_unavailable", err)
	}
	waitFor(t, "the seed's seventh attempt reading the summary", 60*time.Second, func() bool { return served.Load() >= 1 })
	waitFor(t, "the seeded org budget refusing 429 org_budget_exceeded", 5*time.Second, func() bool {
		e := check(failClosedRequest(failClosedOrg))
		return e != nil && e.Code == "org_budget_exceeded"
	})
}

// An org with recorded spend whose config arrives after the summary was
// seeded is seeded by a background poll; until then its blocking budget is
// still held, never checked against a zero counter.
func TestOME1159LateOrgConfigIsHeldUntilItsOwnSeed(t *testing.T) {
	url, _, served := refusingControlPlane(t, 0)
	cfg := config.DefaultConfig()
	cfg.ControlPlane.URL = url
	cfg.Budgets = config.BudgetsConfig{Enabled: false, DefaultPeriod: "monthly"}
	tenants := tenant.NewStore()
	tenants.Set(failClosedFreeOrg, &tenant.OrgConfig{}) // the seed waits for any org config
	plugin, tracker := buildBudgetPlugin(cfg, tenants, nil)
	seedBudgetSpend(cfg, tenants, plugin, tracker, nil, nil, nil)
	if served.Load() == 0 {
		t.Fatal("the seed did not read the summary")
	}
	// The org's config arrives; the very next call must not be admitted.
	tenants.Set(failClosedOrg, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, HardLimit: true}})
	err := plugin.ProcessRequest(context.Background(), failClosedRequest(failClosedOrg)).Error
	if err == nil {
		t.Fatal("a late org's exhausted budget admitted a call before its own seed")
	}
	if err.Code != "budget_state_unavailable" && err.Code != "org_budget_exceeded" {
		t.Fatalf("late org before its seed: %d %s", err.Status, err.Code)
	}
	waitFor(t, "the late org's seeded budget refusing 429 org_budget_exceeded", 5*time.Second, func() bool {
		e := plugin.ProcessRequest(context.Background(), failClosedRequest(failClosedOrg)).Error
		return e != nil && e.Code == "org_budget_exceeded"
	})
}
