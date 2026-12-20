package budget

import (
	"context"
	"testing"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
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
