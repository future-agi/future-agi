package main

import (
	"encoding/json"
	"math"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestOrgAdmissionEstimatorPricesTheWorstCase(t *testing.T) {
	prices := func(providerID, model, endpointID string) (models.PriceCard, bool) {
		if model != "m1" {
			return models.PriceCard{}, false
		}
		return models.PriceCard{Prompt: 0.000001, Completion: 0.000002, Source: "test"}, true
	}
	max := 100
	rc := func(model, mode string) *models.RequestContext {
		return &models.RequestContext{
			EndpointType: "chat", Model: model, Provider: "p",
			Request:  &models.ChatCompletionRequest{Model: model, MaxTokens: &max},
			Metadata: map[string]string{"billing_mode": mode},
		}
	}
	est := orgAdmissionEstimator(prices, nil, nil, 10, 4096)

	byok, ok := est(rc("m1", models.BillingModeBYOK))
	if !ok || byok <= 0 {
		t.Fatalf("BYOK estimate = %v, %v; want a positive priced estimate", byok, ok)
	}
	managed, _ := est(rc("m1", models.BillingModeManaged))
	if want := byok * 1.1; managed < want-0.000002 || managed > want+0.000002 {
		t.Errorf("managed estimate %v, want BYOK %v plus the 10%% markup", managed, byok)
	}
	if _, ok := est(rc("unknown", models.BillingModeBYOK)); ok {
		t.Error("an unpriced model must not be ok")
	}
	nonChat := rc("m1", models.BillingModeBYOK)
	nonChat.EndpointType = "embeddings"
	if usd, ok := est(nonChat); !ok || usd != 0 {
		t.Errorf("non-chat estimate = %v, %v; want 0, true", usd, ok)
	}
}

func TestOrgAdmissionEstimatorUsesOrgCustomPricing(t *testing.T) {
	// Catalogue price: $1/M input, $2/M output.
	prices := func(providerID, model, endpointID string) (models.PriceCard, bool) {
		if model != "m1" {
			return models.PriceCard{}, false
		}
		return models.PriceCard{Prompt: 0.000001, Completion: 0.000002, Source: "test"}, true
	}

	store := tenant.NewStore()
	// Org sets custom pricing 5x higher than catalogue ($5/M input, $10/M output),
	// plus a custom price for an uncatalogued model "custom-only".
	store.Set("org-custom", &tenant.OrgConfig{
		CostTracking: &tenant.CostTrackingConfig{
			Enabled: true,
			CustomPricing: map[string]*tenant.CustomPricing{
				"m1":          {InputPerMTok: 5, OutputPerMTok: 10},
				"custom-only": {InputPerMTok: 3, OutputPerMTok: 6},
				"my-alias":    {InputPerMTok: 4, OutputPerMTok: 8},
			},
		},
	})
	// Org with cost tracking disabled must fall back to catalogue pricing.
	store.Set("org-disabled", &tenant.OrgConfig{
		CostTracking: &tenant.CostTrackingConfig{
			Enabled: false,
			CustomPricing: map[string]*tenant.CustomPricing{
				"m1": {InputPerMTok: 50, OutputPerMTok: 100},
			},
		},
	})
	// Org with model_database partial override (input overridden to 5x, output stays catalogue).
	fivePerMTok := 0.000005
	store.Set("org-override", &tenant.OrgConfig{
		ModelDatabase: &tenant.ModelDatabaseOrgConfig{
			Overrides: map[string]*tenant.ModelOverrideOrgConfig{
				"m1": {
					Pricing: &tenant.ModelPricingOrgConfig{
						InputPerToken: &fivePerMTok,
					},
				},
			},
		},
	})

	max := 1000
	makeRC := func(orgID, model, mode, alias string) *models.RequestContext {
		meta := map[string]string{
			"billing_mode":          mode,
			tenant.MetadataKeyOrgID: orgID,
		}
		if alias != "" {
			meta["model_alias"] = alias
		}
		return &models.RequestContext{
			EndpointType: "chat",
			Model:        model,
			Provider:     "p",
			Request: &models.ChatCompletionRequest{
				Model:     model,
				MaxTokens: &max,
				Messages:  []models.Message{{Role: "user", Content: json.RawMessage(`"hello world"`)}},
			},
			Metadata: meta,
		}
	}

	catEst := orgAdmissionEstimator(prices, nil, nil, 10, 4096)
	orgEst := orgAdmissionEstimator(prices, nil, store.Get, 10, 4096)

	catUSD, ok := catEst(makeRC("org-custom", "m1", models.BillingModeBYOK, ""))
	if !ok || catUSD <= 0 {
		t.Fatalf("catalogue estimate = %v, %v; want positive priced estimate", catUSD, ok)
	}

	// 1. BYOK call with 5x org custom pricing must estimate 5x catalogue.
	customUSD, ok := orgEst(makeRC("org-custom", "m1", models.BillingModeBYOK, ""))
	if !ok {
		t.Fatal("expected org custom price estimate to be ok")
	}
	if want := catUSD * 5; math.Abs(customUSD-want) > 0.000002 {
		t.Fatalf("org custom estimate = %v, want 5x catalogue (%v)", customUSD, want)
	}

	// 2. Uncatalogued model priced in org custom_pricing must succeed.
	uncataloguedUSD, ok := orgEst(makeRC("org-custom", "custom-only", models.BillingModeBYOK, ""))
	if !ok || uncataloguedUSD <= 0 {
		t.Fatalf("uncatalogued org-priced model = %v, %v; want positive ok estimate", uncataloguedUSD, ok)
	}

	// 3. Model alias keyed in org custom_pricing resolves even when upstream model is uncatalogued.
	aliasUSD, ok := orgEst(makeRC("org-custom", "upstream-unlisted", models.BillingModeBYOK, "my-alias"))
	if !ok || aliasUSD <= 0 {
		t.Fatalf("aliased org-priced model = %v, %v; want positive ok estimate", aliasUSD, ok)
	}

	// 4. Managed mode ignores org custom pricing and uses catalogue + 10% markup.
	managedUSD, ok := orgEst(makeRC("org-custom", "m1", models.BillingModeManaged, ""))
	if !ok {
		t.Fatal("expected managed estimate to be ok")
	}
	if want := catUSD * 1.1; math.Abs(managedUSD-want) > 0.000002 {
		t.Fatalf("managed estimate = %v, want catalogue + 10%% (%v)", managedUSD, want)
	}

	// 5. Disabled cost tracking falls back to catalogue pricing.
	disabledUSD, ok := orgEst(makeRC("org-disabled", "m1", models.BillingModeBYOK, ""))
	if !ok || math.Abs(disabledUSD-catUSD) > 0.000002 {
		t.Fatalf("disabled cost_tracking estimate = %v (%v), want catalogue %v", disabledUSD, ok, catUSD)
	}

	// 6. Partial model_database override increases estimate above catalogue without dropping output price.
	overrideUSD, ok := orgEst(makeRC("org-override", "m1", models.BillingModeBYOK, ""))
	if !ok || overrideUSD <= catUSD {
		t.Fatalf("model_database override estimate = %v (%v), want > catalogue %v", overrideUSD, ok, catUSD)
	}

	// 7. Parallel hard-budget holds with 5x org custom price stop at the $5 limit.
	const hardLimit = 5.0
	bigMax := 100000 // at $10/M output = $1.00 per call (vs $0.20 at catalogue)
	var mu sync.Mutex
	reserved := 0.0
	admitted := 0
	var wg sync.WaitGroup
	for i := 0; i < 64; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			rc := makeRC("org-custom", "m1", models.BillingModeBYOK, "")
			rc.Request.MaxTokens = &bigMax
			hold, priced := orgEst(rc)
			if !priced || hold <= 0 {
				t.Errorf("expected priced hold, got %v %v", hold, priced)
				return
			}
			mu.Lock()
			if reserved+hold <= hardLimit {
				reserved += hold
				admitted++
			}
			mu.Unlock()
		}()
	}
	wg.Wait()
	if admitted == 0 || reserved > hardLimit {
		t.Fatalf("admitted=%d reserved=%v; want >0 and <= %v", admitted, reserved, hardLimit)
	}
	if admitted > 5 {
		t.Fatalf("admitted=%d calls under $5 hard limit at ~$1/call org price; expected <= 5", admitted)
	}
}
