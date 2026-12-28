package budget

import (
	"testing"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A day ends while logs of it are in doubt. An org's calls of the next day are not
// lowered for them.
func TestADoubtOfAnEndedPeriodDoesNotLowerTheNextOne(t *testing.T) {
	const orgID = "org-doubt"
	budgets := &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "daily", OrgPeriod: "daily", OrgLimit: 100}
	store := tenant.NewStore()
	store.Set(orgID, &tenant.OrgConfig{Budgets: budgets})
	p := New(nil, testPricing(), true, store)

	spend := tenant.OrgSpendSummary{TotalSpend: 9, PerModel: map[string]float64{"m": 9}}
	start := budgetpkg.PeriodStart("daily", time.Now().UTC()).Format(time.RFC3339)
	p.SeedDoubt(orgID, &tenant.SpendSummary{Period: "daily", PeriodStart: start, Doubt: 1,
		Orgs: map[string]tenant.OrgSpendSummary{orgID: spend},
		Sure: &tenant.SpendSummary{Period: "daily", PeriodStart: start}})
	bc := p.getOrgHierarchy(orgID).getOrCreateCounter("org", "")
	if bc.totalSpend != 9 {
		t.Fatalf("the day counts %v, want 9", bc.totalSpend)
	}

	bc.periodStart = bc.periodStart.AddDate(0, 0, -1)
	p.recordOrgHierarchicalSpend(budgets, nil, orgID, &models.RequestContext{Model: "m", Metadata: map[string]string{}}, 7)
	p.LowerDoubt(orgID, 1, func(string, string) budgetpkg.Spend {
		return budgetpkg.Spend{Total: 5, Models: map[string]float64{"m": 5}}
	}, true)
	if bc.totalSpend != 7 || bc.modelSpend["m"] != 7 {
		t.Errorf("the next day counts %v and %v for the model, want 7", bc.totalSpend, bc.modelSpend["m"])
	}
}
