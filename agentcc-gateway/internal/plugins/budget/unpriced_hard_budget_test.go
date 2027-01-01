package budget

import (
	"context"
	"math"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Sequential BYOK calls to a model with no price at all close a tiny
// hard budget that nothing was booked in before: the first is counted at the
// whole limit. It carries budget_unpriced_warning, so it does not pass in
// silence. New frontier models must exist in modeldb.
func TestOME1479_UnpricedBYOKCallsCloseAHardBudgetAndAreMarked(t *testing.T) {
	store := testTenantStore("org-unpriced", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "daily",
		OrgLimit:      0.0002,
		OrgPeriod:     "daily",
		HardLimit:     true,
		Action:        tenant.BudgetActionBlock,
	})
	p := New(nil, NewPricingLookup(nil), false, store)
	p.SetAdmissionEstimator(stateEstimate(Unpriced))

	admitted := 0
	refused := 0
	for i := 0; i < 5; i++ {
		rc := makeRC("vendor/brand-new-unpriced-model", "openrouter", map[string]string{
			"key_org_id":  "org-unpriced",
			"cost_source": string(models.CostSourceUnpriced),
		})
		res := p.ProcessRequest(context.Background(), rc)
		if res.Error != nil {
			if res.Error.Status != 429 {
				t.Fatalf("call %d: status = %d, want 429 (%v)", i, res.Error.Status, res.Error)
			}
			refused++
			continue
		}
		admitted++
		rc.Response = &models.ChatCompletionResponse{
			Usage: &models.Usage{PromptTokens: 100, CompletionTokens: 50, TotalTokens: 150},
		}
		p.ProcessResponse(context.Background(), rc)
		if rc.Metadata["budget_unpriced_warning"] != "true" {
			t.Fatalf("call %d: expected budget_unpriced_warning=true", i)
		}
	}

	if admitted != 1 || refused != 4 {
		t.Fatalf("admitted=%d refused=%d, want one unpriced call admitted and 4 refused", admitted, refused)
	}
	if spent, _ := p.getCounterSpend(p.getOrgHierarchy("org-unpriced").getOrCreateCounter("org", ""), "daily", p.clock()); spent != 0.0002 {
		t.Fatalf("the unpriced call booked $%v, want the limit, $0.0002", spent)
	}
}

// The table has no Azure price for gpt-6.2-sol. An own-key call to it counts
// the list price of the tokens it used, toward a budget that blocks (not the
// worst case held before the call) and toward one that only warns (not zero).
func TestOwnKeyCallWithoutAProviderPriceCountsTheTokensItUsed(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	want, ok := db.CalculateCost("gpt-6.2-sol", 100, 200, modeldb.CostOptions{})
	if !ok || want >= 0.64 {
		t.Fatalf("gpt-6.2-sol list cost = %v (%t)", want, ok)
	}
	for _, action := range []string{tenant.BudgetActionBlock, tenant.BudgetActionWarn, tenant.BudgetActionThrottle} {
		t.Run(action, func(t *testing.T) {
			store := testTenantStore("org-azure", &tenant.BudgetsConfig{
				Enabled: true, DefaultPeriod: "monthly", OrgLimit: 500, HardLimit: action == tenant.BudgetActionBlock, Action: action,
			})
			budget := New(nil, NewPricingLookup(nil), false, store)
			budget.SetAdmissionEstimator(fixedEstimate(0.64))
			cost := costplugin.New(true, func() *modeldb.ModelDB { return db }, store, nil)
			for range 3 {
				rc := makeRC("gpt-6.2-sol", "azure", map[string]string{tenant.MetadataKeyOrgID: "org-azure"})
				if res := budget.ProcessRequest(context.Background(), rc); res.Error != nil {
					t.Fatalf("refused: %v", res.Error)
				}
				rc.Response = &models.ChatCompletionResponse{Usage: models.MeasuredUsage(100, 200)}
				cost.ProcessResponse(context.Background(), rc) // before the budget, as the engine runs them
				budget.ProcessResponse(context.Background(), rc)
			}
			if got := counted(budget, "org-azure", "org", ""); math.Abs(got-3*want) > 1e-9 {
				t.Fatalf("budget counted $%v for three calls, want $%v", got, 3*want)
			}
		})
	}
}

func TestOME1479_ModelDBPricesNewFrontierModels(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	required := []string{
		"qwen4-max",
		"qwen4-35b-a3b",
		"glm-5.4",
		"minimax-m4",
		"muse-ember",
		"dashscope/qwen3.8-flash",
	}
	for _, id := range required {
		info, ok := db.Get(id)
		if !ok || !info.Pricing.HasPricing() {
			t.Fatalf("modeldb missing pricing for %q (ok=%v info=%+v)", id, ok, info)
		}
	}
}
