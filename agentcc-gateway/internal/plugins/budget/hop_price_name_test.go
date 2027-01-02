package budget

import (
	"context"
	"testing"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A router has a price for the name that a model is sent to it with, and none for the
// name without the maker's part. The maker has one for the name without its own. Either
// way a fallback call holds its cost against the limit of the model.
func TestAFallbackIsPricedUnderTheNameThatIsSent(t *testing.T) {
	for provider, priced := range map[string]string{"router": "maker/spare", "maker": "spare"} {
		tracker := budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, Keys: map[string]config.BudgetLevelConfig{
			"k1": {Limit: 1000, Period: "monthly", PerModel: map[string]float64{"spare": 4}},
		}})
		p := New(tracker, nil, true, nil)
		p.SetAdmissionEstimator(func(_ context.Context, _ *models.RequestContext, a Attempt) CallEstimate {
			if a.Model != "" && (a.Provider != provider || a.Model != priced) {
				return CallEstimate{State: Unpriced}
			}
			return CallEstimate{State: Estimated, USD: 3}
		})
		fallsBack := func() bool {
			rc := &models.RequestContext{Model: "primary", Request: &models.ChatCompletionRequest{Model: "primary"},
				Metadata: map[string]string{"auth_key_name": "k1"}}
			if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
				t.Fatal(res.Error)
			}
			return p.CheckHop(context.Background(), rc, provider, "maker/spare") == nil
		}
		if first, second := fallsBack(), fallsBack(); !first || second {
			t.Errorf("%s: with room for one call of two, the first goes through: %v, the second: %v", provider, first, second)
		}
	}
}

// A model that is free under the name that is sent holds nothing, also when the name
// without its first part has a price.
func TestAFreeFallbackHoldsNothing(t *testing.T) {
	tracker := budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, Keys: map[string]config.BudgetLevelConfig{
		"k1": {Limit: 1000, Period: "monthly", PerModel: map[string]float64{"spare": 4}},
	}})
	p := New(tracker, nil, true, nil)
	p.SetAdmissionEstimator(func(_ context.Context, _ *models.RequestContext, a Attempt) CallEstimate {
		if a.Model == "maker/spare" {
			return CallEstimate{State: Estimated}
		}
		return CallEstimate{State: Estimated, USD: 3}
	})
	for n := range 3 {
		rc := &models.RequestContext{Model: "primary", Request: &models.ChatCompletionRequest{Model: "primary"},
			Metadata: map[string]string{"auth_key_name": "k1"}}
		if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
			t.Fatal(res.Error)
		}
		if err := p.CheckHop(context.Background(), rc, "router", "maker/spare"); err != nil {
			t.Fatalf("free call %d is refused: %v", n+1, err)
		}
	}
}
