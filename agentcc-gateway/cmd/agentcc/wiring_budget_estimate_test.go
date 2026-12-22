package main

import (
	"math"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func estimateRC(model, provider, mode, endpoint string) *models.RequestContext {
	max := 1000
	return &models.RequestContext{
		EndpointType: endpoint, Model: model, Provider: provider,
		Request:  &models.ChatCompletionRequest{Model: model, MaxTokens: &max},
		Metadata: map[string]string{"billing_mode": mode, tenant.MetadataKeyOrgID: "org"},
	}
}

// realEstimator is the estimator main wires: the gateway's bundled prices,
// and the cost plugin's own resolution for a call on the org's provider.
func realEstimator(org *tenant.OrgConfig) func(*models.RequestContext) budgetplugin.CallEstimate {
	db := modeldb.New(modeldb.BundledModels, nil)
	getDB := func() *modeldb.ModelDB { return db }
	tenants := tenant.NewStore()
	if org != nil {
		tenants.Set("org", org)
	}
	prices := server.ModelDBPriceLookup(getDB)
	cost := costplugin.New(true, getDB, tenants, nil)
	cost.SetPricer(costplugin.NewPricer(getDB, func() models.PriceLookup { return prices }))
	return orgAdmissionEstimator(prices, cost.AdmissionPrice, nil, 10, 4096)
}

func TestOrgAdmissionEstimatorPricesTheWorstCase(t *testing.T) {
	est := realEstimator(nil)
	byok := est(estimateRC("gpt-4o", "openai", models.BillingModeBYOK, "chat"))
	if byok.State != budgetplugin.Estimated || byok.USD <= 0 {
		t.Fatalf("BYOK estimate = %+v; want a positive one", byok)
	}
	managed := est(estimateRC("gpt-4o", "openai", models.BillingModeManaged, "chat"))
	if want := byok.USD * 1.1; math.Abs(managed.USD-want) > 0.000002 {
		t.Errorf("managed estimate %v, want BYOK %v plus the 10%% markup", managed, byok)
	}
}

// A call is held at the price it is booked at: the org's own, above or below
// the catalogue's, for a call on its own provider, and never for a managed
// call.
func TestOrgAdmissionEstimatorUsesTheOrgPrice(t *testing.T) {
	const model = "gpt-4o"
	catalogue := realEstimator(nil)(estimateRC(model, "openai", models.BillingModeBYOK, "chat")).USD
	listed, _ := modeldb.New(modeldb.BundledModels, nil).Get(model)
	rate := func(perToken, factor float64) *float64 { v := perToken * factor; return &v }
	custom := func(factor float64) *tenant.OrgConfig {
		return &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{
			model: {InputPerMTok: listed.Pricing.InputPerToken * 1e6 * factor, OutputPerMTok: listed.Pricing.OutputPerToken * 1e6 * factor},
		}}}
	}
	override := func(factor float64) *tenant.OrgConfig {
		return &tenant.OrgConfig{ModelDatabase: &tenant.ModelDatabaseOrgConfig{Overrides: map[string]*tenant.ModelOverrideOrgConfig{
			model: {Pricing: &tenant.PricingOverrideOrg{
				InputPerToken: rate(listed.Pricing.InputPerToken, factor), OutputPerToken: rate(listed.Pricing.OutputPerToken, factor)}},
		}}}
	}
	off := custom(5)
	off.CostTracking.Enabled = false
	for _, tc := range []struct {
		name string
		org  *tenant.OrgConfig
		mode string
		want float64
	}{
		{"custom price above the catalogue", custom(5), models.BillingModeBYOK, 5},
		{"custom price below the catalogue", custom(0.2), models.BillingModeBYOK, 0.2},
		{"custom price of 0", custom(0), models.BillingModeBYOK, 0},
		{"custom price with cost tracking off", off, models.BillingModeBYOK, 1},
		{"model override", override(5), models.BillingModeBYOK, 5},
		{"managed call", custom(5), models.BillingModeManaged, 1.1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := realEstimator(tc.org)(estimateRC(model, "openai", tc.mode, "chat"))
			if want := catalogue * tc.want; got.State != budgetplugin.Estimated || math.Abs(got.USD-want) > 0.00001 {
				t.Errorf("estimate = %+v, want %v", got, want)
			}
		})
	}
}

// What a call without an estimate is held at depends on whether it has a
// price at all.
func TestOrgAdmissionEstimatorTellsFreeUnpricedAndUnestimatedApart(t *testing.T) {
	priceUnknown := &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{
		"in-house": {InputPerMTok: 1, OutputPerMTok: 1},
	}}}
	for _, tc := range []struct {
		name, model, provider, endpoint string
		org                             *tenant.OrgConfig
		want                            budgetplugin.EstimateState
	}{
		{"listed at $0", "ollama/llama3", "ollama", "chat", nil, budgetplugin.Estimated},
		{"no price", "in-house", "acme", "chat", nil, budgetplugin.Unpriced},
		{"no price until the org sets one", "in-house", "acme", "chat", priceUnknown, budgetplugin.Estimated},
		{"embedding", "text-embedding-3-small", "openai", "embedding", nil, budgetplugin.Unestimated},
		{"embedding with no price", "in-house", "acme", "embedding", nil, budgetplugin.Unpriced},
		{"image", "dall-e-3", "openai", "image", nil, budgetplugin.Unestimated},
		{"image with no price", "in-house", "acme", "image", nil, budgetplugin.Unpriced},
		{"speech", "tts-1", "openai", "speech", nil, budgetplugin.Unestimated},
		{"speech with no price", "in-house", "acme", "speech", nil, budgetplugin.Unpriced},
		{"transcription", "whisper-1", "openai", "transcription", nil, budgetplugin.Unestimated},
		{"rerank with no price", "in-house", "acme", "rerank", nil, budgetplugin.Unpriced},
		{"ocr with no price", "in-house", "acme", "ocr", nil, budgetplugin.Unpriced},
		{"responses", "gpt-4o", "openai", "responses", nil, budgetplugin.Unestimated},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := estimateRC(tc.model, tc.provider, models.BillingModeBYOK, tc.endpoint)
			if tc.endpoint != "chat" {
				rc.Request = nil
			}
			got := realEstimator(tc.org)(rc)
			if got.State != tc.want {
				t.Fatalf("estimate = %+v, want state %d", got, tc.want)
			}
			if tc.name == "listed at $0" && got.USD != 0 {
				t.Errorf("a free model is estimated at $%v", got.USD)
			}
		})
	}
}
