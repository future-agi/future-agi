package budget

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// OME-1479: Sequential unpriced BYOK calls under a tiny hard budget must emit
// budget_unpriced_warning and debit their pre-call reservation rather than
// silently running forever at $0, and new frontier models must exist in modeldb.
func TestOME1479_UnpricedBYOKCallsUnderHardBudgetDebitReservationAndRefuse(t *testing.T) {
	store := testTenantStore("org-unpriced", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "daily",
		OrgLimit:      0.0002,
		OrgPeriod:     "daily",
		HardLimit:     true,
		Action:        tenant.BudgetActionBlock,
	})
	p := New(nil, NewPricingLookup(nil), false, store)
	p.SetAdmissionEstimator(fixedEstimate(0.0001))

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

	if admitted != 2 || refused != 3 {
		t.Fatalf("admitted=%d refused=%d, want admitted=2 refused=3 under $0.0002 hard budget with $0.0001 reservation", admitted, refused)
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
