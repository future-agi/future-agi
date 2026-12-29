package budget

import (
	"context"
	"testing"
	"testing/synctest"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Two gateways that take their calls in the same instant hold each of them in the
// shared ledger: no hold has the name of another gateway's, which would take its
// place there. In the test's bubble every call comes at the same time.
func TestGatewaysGiveTheirHoldsDifferentNames(t *testing.T) {
	for name, tc := range map[string]struct {
		gateway func() *Plugin
		call    func() *models.RequestContext
	}{
		"config file": {func() *Plugin {
			cfg := keyLevel(routedLevel(10, nil))
			cfg.Enabled, cfg.DefaultPeriod = true, "monthly"
			return New(budgetpkg.NewTracker(cfg), testPricing(), true, nil)
		}, func() *models.RequestContext { return routedCall("asked", "asked") }},
		"organization": {func() *Plugin {
			return New(nil, testPricing(), false, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{Limit: 10})))
		}, func() *models.RequestContext { return holdRulesRC("gpt-4o") }},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				shared := newFakeSharedHoldBackend()
				gateways := []*Plugin{tc.gateway(), tc.gateway()}
				for _, p := range gateways {
					p.SetRedisBudget(shared)
					p.ShareGlobalBudgets()
					p.SetAdmissionEstimator(fixedEstimate(3))
				}
				admitted := 0
				for range 5 {
					for _, p := range gateways {
						if res := p.ProcessRequest(context.Background(), tc.call()); res.Error == nil {
							admitted++
						}
					}
				}
				if admitted != 3 {
					t.Errorf("%d calls of $3 at once under $10, want 3", admitted)
				}
			})
		})
	}
}
