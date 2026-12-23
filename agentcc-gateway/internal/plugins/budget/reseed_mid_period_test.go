package budget

import (
	"context"
	"testing"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestReseedOrg_MidPeriodBudgetEnableEnforcesRecordedSpend(t *testing.T) {
	t.Parallel()

	const orgID = "org-mid-period"
	store := tenant.NewStore()
	// Org starts with budgets disabled (after startup restore already ran).
	store.Set(orgID, &tenant.OrgConfig{
		Budgets: &tenant.BudgetsConfig{Enabled: false},
	})

	p := New(nil, testPricing(), true, store)
	ledger := newKeySeedRecorder()
	p.SetRedisBudget(ledger)
	restore := p.NewStartupRestore()
	restore.ConfigChanged(orgID)
	restore.Restore(&tenant.SpendSummary{
		Period:      "monthly",
		PeriodStart: budgetpkg.PeriodStart("monthly", time.Now().UTC()).Format(time.RFC3339),
		Orgs:        map[string]tenant.OrgSpendSummary{},
	})

	// Mid-day, admin enables a $0.01 daily hard block budget after $0.094 was already spent today.
	store.Set(orgID, &tenant.OrgConfig{
		Budgets: &tenant.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "daily",
			OrgLimit:      0.01,
			OrgPeriod:     "daily",
			HardLimit:     true,
		},
	})
	p.InvalidateOrg(orgID)

	loadedPeriods := []string{}
	p.ReseedOrg(orgID, "", func(period string) *tenant.SpendSummary {
		loadedPeriods = append(loadedPeriods, period)
		return &tenant.SpendSummary{
			Period:      period,
			PeriodStart: budgetpkg.PeriodStart(period, time.Now().UTC()).Format(time.RFC3339),
			Orgs: map[string]tenant.OrgSpendSummary{
				orgID: {TotalSpend: 0.094},
			},
		}
	})

	if len(loadedPeriods) != 1 || loadedPeriods[0] != "daily" {
		t.Fatalf("loaded periods = %v, want [daily]", loadedPeriods)
	}
	if got := ledger.seeds[[4]string{orgID, "org", "", "daily"}]; got != 0.094 {
		t.Fatalf("redis floor seed = %v, want 0.094", got)
	}

	// Verify in-memory enforcement immediately blocks the next request with 429.
	p.SetRedisBudget(nil)
	rc := makeRC("test-model", "test-provider", map[string]string{
		tenant.MetadataKeyOrgID: orgID,
	})
	res := p.ProcessRequest(context.Background(), rc)
	if res.Action != pipeline.ShortCircuit || res.Error == nil || res.Error.Status != 429 {
		t.Fatalf("ProcessRequest = (%v, %v), want ShortCircuit with 429 after mid-period budget enable", res.Action, res.Error)
	}
}

func TestStartupRestore_DailyBudgetOverMonthlySnapshotAndRestartReseed(t *testing.T) {
	t.Parallel()

	const orgID = "org-daily-restart"
	store := tenant.NewStore()
	store.Set(orgID, &tenant.OrgConfig{
		Budgets: &tenant.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "daily",
			OrgLimit:      0.01,
			OrgPeriod:     "daily",
			HardLimit:     true,
		},
	})

	// Simulate fresh process after restart where startup fetches a monthly summary,
	// while the org enforces a daily budget with $0.094 already spent today.
	p := New(nil, testPricing(), true, store)
	restore := p.NewStartupRestore()
	var reseededPeriods []string
	restore.SetReseedLoader(func(period string) *tenant.SpendSummary {
		reseededPeriods = append(reseededPeriods, period)
		return &tenant.SpendSummary{
			Period:      period,
			PeriodStart: budgetpkg.PeriodStart(period, time.Now().UTC()).Format(time.RFC3339),
			Orgs: map[string]tenant.OrgSpendSummary{
				orgID: {TotalSpend: 0.094},
			},
		}
	})
	// Org config arrives before Restore completes.
	restore.ConfigChanged(orgID)
	restore.Restore(&tenant.SpendSummary{
		Period:      "monthly",
		PeriodStart: budgetpkg.PeriodStart("monthly", time.Now().UTC()).Format(time.RFC3339),
		Orgs: map[string]tenant.OrgSpendSummary{
			orgID: {TotalSpend: 0.50},
		},
	})

	if len(reseededPeriods) != 1 || reseededPeriods[0] != "daily" {
		t.Fatalf("reseeded periods = %v, want [daily]", reseededPeriods)
	}

	rc := makeRC("test-model", "test-provider", map[string]string{
		tenant.MetadataKeyOrgID: orgID,
	})
	res := p.ProcessRequest(context.Background(), rc)
	if res.Action != pipeline.ShortCircuit || res.Error == nil || res.Error.Status != 429 {
		t.Fatalf("ProcessRequest after restart = (%v, %v), want 429", res.Action, res.Error)
	}
}

func TestOrgBudgetPeriods_CollectsDistinctConfiguredPeriods(t *testing.T) {
	t.Parallel()

	const orgID = "org-multi-period"
	store := testTenantStore(orgID, &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "daily",
		OrgLimit:      5,
		Keys: map[string]*tenant.BudgetLevelConfig{
			"k1": {Limit: 20, Period: "monthly"},
		},
		Users: map[string]*tenant.BudgetLevelConfig{
			"u1": {Limit: 10, Period: "weekly"},
		},
	})
	p := New(nil, testPricing(), true, store)
	periods := p.OrgBudgetPeriods(orgID)
	got := map[string]bool{}
	for _, per := range periods {
		got[per] = true
	}
	for _, want := range []string{"daily", "monthly", "weekly"} {
		if !got[want] {
			t.Errorf("OrgBudgetPeriods = %v, missing %q", periods, want)
		}
	}
}

// Without Redis, a budget changed to a longer period counts what the org spent
// earlier in it, though the counter started in a shorter one.
func TestReseedOrg_LongerPeriodCountsItsEarlierSpend(t *testing.T) {
	t.Parallel()
	const orgID = "org-longer-period"
	for name, periods := range map[string][]string{
		"daily to monthly":        {"daily", "monthly"},
		"first budget over total": {"", "total"},
		"monthly, daily and back": {"monthly", "daily", "monthly"},
	} {
		t.Run(name, func(t *testing.T) {
			store := tenant.NewStore()
			p := New(nil, testPricing(), true, store)
			call := func() *models.RequestContext {
				return makeRC("test-model", "test-provider", map[string]string{tenant.MetadataKeyOrgID: orgID, "cost": "1"})
			}
			for i, period := range periods {
				if i > 0 {
					p.ProcessResponse(context.Background(), call())
				}
				store.Set(orgID, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: period != "", OrgLimit: 50, OrgPeriod: period, HardLimit: true}})
			}
			p.ReseedOrg(orgID, "", func(period string) *tenant.SpendSummary {
				return &tenant.SpendSummary{
					Period:      period,
					PeriodStart: budgetpkg.PeriodStart(period, time.Now().UTC()).Format(time.RFC3339),
					Orgs:        map[string]tenant.OrgSpendSummary{orgID: {TotalSpend: 94}},
				}
			})
			if res := p.ProcessRequest(context.Background(), call()); res.Error == nil || res.Error.Code != "org_budget_exceeded" {
				t.Fatalf("a call after 94 USD of a 50 USD budget: %+v, want org_budget_exceeded", res.Error)
			}
		})
	}
}

func TestSeedCounter_ComparesPeriodsNotStarts(t *testing.T) {
	t.Parallel()
	// Wednesday 2 December 2026; its week starts on Monday 30 November.
	now := time.Date(2026, 12, 2, 12, 0, 0, 0, time.UTC)
	for _, tc := range []struct {
		name, counted, period string
		at                    time.Time // of the seed; the counter is at now
		want                  float64
	}{
		{"daily to monthly", "daily", "monthly", now, 94},
		{"monthly to a week that began before it", "monthly", "weekly", now, 94},
		{"daily to total", "daily", "total", now, 94},
		{"the same period", "monthly", "monthly", now, 94},
		{"a counter already in the next month", "monthly", "monthly", now.AddDate(0, 0, -3), 2},
		{"a day already in the next month", "daily", "monthly", now.AddDate(0, 0, -3), 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			before := budgetpkg.PeriodStart(tc.counted, now)
			bc := &orgBudgetCounter{periodStart: before, totalSpend: 2}
			seedCounter(bc, tc.period, tc.at, 94, nil)
			wantStart := budgetpkg.PeriodStart(tc.period, tc.at)
			if tc.want == 2 {
				wantStart = before
			}
			if bc.totalSpend != tc.want || !bc.periodStart.Equal(wantStart) {
				t.Fatalf("counter = %v from %v, want %v from %v", bc.totalSpend, bc.periodStart, tc.want, wantStart)
			}
		})
	}
}
