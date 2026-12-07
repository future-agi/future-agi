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
		seedGlobalOrgSpend(tracker, "monthly", summary)
		total, models := tracker.GetSpend("org", "")
		if total != 12 || !reflect.DeepEqual(models, wantModels) {
			t.Fatalf("restore %d: got %v %v, want 12 %v", i+1, total, models, wantModels)
		}
	}
	summary.PeriodStart = start.AddDate(0, -1, 0).Format(time.RFC3339)
	delete(summary.Orgs, "two")
	seedGlobalOrgSpend(tracker, "monthly", summary)
	if total, _ := tracker.GetSpend("org", ""); total != 12 {
		t.Fatalf("previous window changed current spend to %v", total)
	}
}
