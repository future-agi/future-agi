package budget

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// OME-1479: Sequential BYOK calls to a model with no price at all, under a tiny
// hard budget, are all admitted and count for $0, never for a guess, and each
// one carries budget_unpriced_warning so that they do not pass in silence. New
// frontier models must exist in modeldb.
func TestOME1479_UnpricedBYOKCallsUnderHardBudgetAreAdmittedAtZeroAndMarked(t *testing.T) {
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

	if admitted != 5 || refused != 0 {
		t.Fatalf("admitted=%d refused=%d, want all 5 unpriced calls admitted", admitted, refused)
	}
	if spent, _ := p.getCounterSpend(p.getOrgHierarchy("org-unpriced").getOrCreateCounter("org", ""), "daily", p.clock()); spent != 0 {
		t.Fatalf("unpriced calls booked $%v, want $0", spent)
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
