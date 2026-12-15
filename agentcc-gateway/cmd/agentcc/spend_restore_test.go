package main

import (
	"reflect"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestGlobalOrgSpendRestore(t *testing.T) {
	tracker := budget.NewTracker(config.BudgetsConfig{Org: &config.BudgetLevelConfig{Period: "monthly"}})
	start := budget.PeriodStart("monthly", time.Now().UTC())
	summary := &tenant.SpendSummary{
		Period: "monthly", PeriodStart: start.Format(time.RFC3339),
		Orgs: map[string]tenant.OrgSpendSummary{
			"one": {TotalSpend: 5, PerModel: map[string]float64{"shared": 3, "a": 2}},
			"two": {TotalSpend: 7, PerModel: map[string]float64{"shared": 6, "b": 1}},
		},
	}
	wantModels := map[string]float64{"shared": 9, "a": 2, "b": 1}
	for i := 0; i < 2; i++ {
		seedGlobalOrgSpend(tracker, "monthly", "monthly", summary)
		total, models := tracker.GetSpend("org", "")
		if total != 12 || !reflect.DeepEqual(models, wantModels) {
			t.Fatalf("restore %d: got %v %v, want 12 %v", i+1, total, models, wantModels)
		}
	}
	summary.PeriodStart = start.AddDate(0, -1, 0).Format(time.RFC3339)
	delete(summary.Orgs, "two")
	seedGlobalOrgSpend(tracker, "monthly", "monthly", summary)
	if total, _ := tracker.GetSpend("org", ""); total != 12 {
		t.Fatalf("previous window changed current spend to %v", total)
	}
}

func TestGlobalOrgSpendRestoreUsesTheConfiguredPeriodName(t *testing.T) {
	// An unrecognised name is tracked as monthly but keyed by its own name.
	tracker := budget.NewTracker(config.BudgetsConfig{Org: &config.BudgetLevelConfig{Period: "billing-cycle"}})
	start := budget.PeriodStart("monthly", time.Now().UTC())
	summary := &tenant.SpendSummary{
		Period: "monthly", PeriodStart: start.Format(time.RFC3339),
		Orgs: map[string]tenant.OrgSpendSummary{"one": {TotalSpend: 4}},
	}
	seedGlobalOrgSpend(tracker, "monthly", "billing-cycle", summary)
	if total, _ := tracker.GetSpend("org", ""); total != 4 {
		t.Fatalf("got %v, want 4", total)
	}
}
