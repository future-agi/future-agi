package cost

import (
	"context"
	"fmt"
	"math"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// endpointDBB2 holds the rows of public's endpointDB the tests here need: the
// table lists gemini-4-argon only under a provider prefix, with no bare entry.
func endpointDBB2() *modeldb.ModelDB {
	return modeldb.New(map[string]*modeldb.ModelInfo{
		"gemini/gemini-4-argon":    {ID: "gemini/gemini-4-argon", Pricing: modeldb.PricingInfo{InputPerToken: 2e-6, OutputPerToken: 1e-5}},
		"vertex_ai/gemini-4-argon": {ID: "vertex_ai/gemini-4-argon", Pricing: modeldb.PricingInfo{InputPerToken: 4e-6, OutputPerToken: 2e-5}},
	}, nil)
}

func endpointRCB2(endpoint, model string) *models.RequestContext {
	rc := models.AcquireRequestContext()
	rc.EndpointType = endpoint
	rc.Model = model
	return rc
}

func pricedByB2(t *testing.T, p *Plugin, rc *models.RequestContext, want float64) {
	t.Helper()
	p.ProcessResponse(context.Background(), rc)
	got := rc.Metadata["cost"]
	if want == 0 {
		if got != "" || rc.Metadata["cost_source"] != CostSourceUnpriced {
			t.Fatalf("cost = %q, cost_source = %q; want no cost, marked unpriced", got, rc.Metadata["cost_source"])
		}
		return
	}
	// The cost is recorded to six decimals.
	var cost float64
	if _, err := fmt.Sscan(got, &cost); err != nil || math.Abs(cost-want) > 1e-6 {
		t.Fatalf("cost = %q, want %.6f", got, want)
	}
}

// The table lists gemini-4-argon only under "gemini/" and "vertex_ai/". The
// provider's ID need not be either: the provider states the table's name for
// itself. One that states none is not guessed at.
//
// Here, unlike public, an ID the console presets map to a table prefix
// ("google" to "gemini", modeldb.DBPrefix) is priced under that prefix before
// the provider is asked, so "google" may be priced without asking; when it is
// asked, it must be for org-1's "google". "google_ai" maps to nothing, so it
// pins the asking strictly, as public's "google" row does.
func TestChatCostUnderTheNameTheProviderStatesB2(t *testing.T) {
	tables := map[string]string{"vertex_ai_global": "vertex_ai", "google": "gemini", "google_ai": "gemini"}
	for _, tc := range []struct {
		provider string
		want     float64
		preset   bool // priced under modeldb.DBPrefix(provider) without asking
	}{
		{"vertex_ai_global", 1000*4e-6 + 100*2e-5, false},
		{"google", 1000*2e-6 + 100*1e-5, true},
		{"google_ai", 1000*2e-6 + 100*1e-5, false},
		{"custom", 0, false},
	} {
		t.Run(tc.provider, func(t *testing.T) {
			db := endpointDBB2()
			p := New(true, func() *modeldb.ModelDB { return db }, nil, nil)
			var asked [2]string
			p.SetPriceTables(func(orgID, providerID string) string {
				asked = [2]string{orgID, providerID}
				return tables[providerID]
			})
			rc := endpointRCB2("chat", "gemini-4-argon")
			rc.Provider = tc.provider
			rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"
			rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 1000, CompletionTokens: 100}}
			pricedByB2(t, p, rc, tc.want)
			if tc.preset && asked == [2]string{} {
				if modeldb.DBPrefix(tc.provider) != tables[tc.provider] {
					t.Fatalf("%q was priced without asking, but its preset prefix is %q, not the %q it states", tc.provider, modeldb.DBPrefix(tc.provider), tables[tc.provider])
				}
				return
			}
			if asked != [2]string{"org-1", tc.provider} {
				t.Errorf("asked for the name of %q, want org-1's %q", asked, tc.provider)
			}
		})
	}
}
