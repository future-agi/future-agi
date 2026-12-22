package cost

import (
	"context"
	"fmt"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A budget holds a call at AdmissionPrice and books it at what FinalizeRequest
// records. The two must name the same price for the same call, or the held and
// the spent amounts drift apart: here the cost computed from the price read
// before the call is the cost recorded after it.
func TestAdmissionPriceIsThePriceRecordedAfterTheCall(t *testing.T) {
	const in, out = 1000, 500
	custom := func(model string, perMTok float64) *tenant.OrgConfig {
		return &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true,
			CustomPricing: map[string]*tenant.CustomPricing{model: {InputPerMTok: perMTok, OutputPerMTok: perMTok}}}}
	}
	off := custom("gpt-4o-mini", 100)
	off.CostTracking.Enabled = false
	rate := 4e-6
	override := &tenant.OrgConfig{ModelDatabase: &tenant.ModelDatabaseOrgConfig{Overrides: map[string]*tenant.ModelOverrideOrgConfig{
		"gpt-4o-mini": {Pricing: &tenant.PricingOverrideOrg{InputPerToken: &rate}}, // the output price stays the catalogue's
	}}}
	for _, tc := range []struct {
		name, provider, model string
		org                   *tenant.OrgConfig
		failed                string // the model asked for, when model served as its fallback
		unpriced, free        bool
	}{
		{name: "catalogue", provider: "openai", model: "gpt-4o-mini"},
		{name: "custom price", provider: "openai", model: "gpt-4o-mini", org: custom("gpt-4o-mini", 100)},
		{name: "custom price on a model the catalogue misses", provider: "acme", model: "in-house", org: custom("in-house", 100)},
		{name: "custom price keyed by provider and model", provider: "openai", model: "gpt-4o-mini", org: custom("openai/gpt-4o-mini", 100)},
		{name: "custom price with cost tracking off", provider: "openai", model: "gpt-4o-mini", org: off},
		{name: "override", provider: "openai", model: "gpt-4o-mini", org: override},
		{name: "listed at $0", provider: "ollama", model: "ollama/llama3", free: true},
		{name: "custom price of $0", provider: "openai", model: "gpt-4o-mini", org: custom("gpt-4o-mini", 0), free: true},
		{name: "no price", provider: "acme", model: "in-house", unpriced: true},
		{name: "fallback to a listed model", provider: "openai", model: "gpt-4o-mini", failed: "gpt-4o"},
		{name: "fallback from a model with a custom price", provider: "openai", model: "gpt-4o-mini", failed: "gpt-4o", org: custom("gpt-4o", 100)},
		{name: "fallback to a model with a custom price", provider: "openai", model: "gpt-4o-mini", failed: "gpt-4o", org: custom("gpt-4o-mini", 100)},
		{name: "fallback to a model with no price", provider: "acme", model: "in-house", failed: "gpt-4o", unpriced: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			db := modeldb.New(modeldb.BundledModels, nil)
			store := tenant.NewStore()
			if tc.org != nil {
				store.Set("org-1", tc.org)
			}
			p := New(true, func() *modeldb.ModelDB { return db }, store, nil)
			call := func(asked string) *models.RequestContext {
				rc := newRC(asked, in, out)
				rc.Provider, rc.EndpointType = tc.provider, "chat"
				rc.Request = &models.ChatCompletionRequest{Model: asked}
				rc.Metadata["billing_mode"] = models.BillingModeBYOK
				rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"
				return rc
			}

			before := call(tc.model)
			before.Response = nil
			card, priced := p.AdmissionPrice(before, tc.provider, tc.model)
			if priced == tc.unpriced || card.ExplicitFree != tc.free {
				t.Fatalf("before the call: priced = %v, free = %v; want %v, %v", priced, card.ExplicitFree, !tc.unpriced, tc.free)
			}

			kind, after := models.AttemptPrimary, call(tc.model)
			if tc.failed != "" {
				kind, after = models.AttemptModelFallback, call(tc.failed)
				after.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: tc.provider, Model: tc.failed,
					CredentialType: models.CredentialBYOK, Outcome: models.OutcomeError})
			}
			after.ResolvedModel = tc.model
			after.AddAttempt(models.Attempt{Kind: kind, Provider: tc.provider, Model: tc.model,
				CredentialType: models.CredentialBYOK, Outcome: models.OutcomeSuccess})
			p.ProcessResponse(context.Background(), after)

			if got := after.Metadata["cost_source"] == string(models.CostSourceUnpriced); got != tc.unpriced {
				t.Fatalf("after the call: cost_source = %q, want unpriced = %v", after.Metadata["cost_source"], tc.unpriced)
			}
			got, want := after.Metadata["cost"], fmt.Sprintf("%.6f", in*card.Prompt+out*card.Completion)
			if got == "" {
				got = "0.000000" // a free or unpriced call records no amount
			}
			if got != want {
				t.Errorf("recorded $%s, want $%s from the price read before the call", got, want)
			}
		})
	}
}
