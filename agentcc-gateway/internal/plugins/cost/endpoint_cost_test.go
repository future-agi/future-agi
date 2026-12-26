package cost

import (
	"context"
	"fmt"
	"math"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// endpointDB prices models the way the bundled table keys them.
func endpointDB() *modeldb.ModelDB {
	return modeldb.New(map[string]*modeldb.ModelInfo{
		"perplexity/sonar": {ID: "perplexity/sonar", Pricing: modeldb.PricingInfo{InputPerToken: 1e-6, OutputPerToken: 1e-6}},
		// Perplexity's Agent API rates: its own Sonar, and a Google model it
		// resells above Google's price.
		"perplexity/perplexity/sonar":                         {ID: "perplexity/perplexity/sonar", Pricing: modeldb.PricingInfo{InputPerToken: 2.5e-7, OutputPerToken: 2.5e-6}},
		"perplexity/google/gemini-3.6-flash":                  {ID: "perplexity/google/gemini-3.6-flash", Pricing: modeldb.PricingInfo{InputPerToken: 1.5e-6, OutputPerToken: 7.5e-6}},
		"gemini-3.6-flash":                                    {ID: "gemini-3.6-flash", Pricing: modeldb.PricingInfo{InputPerToken: 7.5e-7, OutputPerToken: 3.75e-6}},
		"fireworks_ai/accounts/fireworks/models/glm-5p3":      {ID: "fireworks_ai/accounts/fireworks/models/glm-5p3", Pricing: modeldb.PricingInfo{InputPerToken: 1.4e-6, OutputPerToken: 4.4e-6}},
		"together_ai/meta-llama/Llama-3.3-70B-Instruct-Turbo": {ID: "together_ai/meta-llama/Llama-3.3-70B-Instruct-Turbo", Pricing: modeldb.PricingInfo{InputPerToken: 8.8e-7, OutputPerToken: 8.8e-7}},
	}, nil)
}

func endpointRC(endpoint, model string) *models.RequestContext {
	rc := models.AcquireRequestContext()
	rc.EndpointType = endpoint
	rc.Model = model
	return rc
}

func priced(t *testing.T, rc *models.RequestContext, want float64) {
	t.Helper()
	db := endpointDB()
	pricedBy(t, New(true, func() *modeldb.ModelDB { return db }, nil, nil), rc, want)
}

func pricedBy(t *testing.T, p *Plugin, rc *models.RequestContext, want float64) {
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
	if _, err := fmtSscan(got, &cost); err != nil || math.Abs(cost-want) > 1e-6 {
		t.Fatalf("cost = %q, want %.6f", got, want)
	}
}

// The table spells some providers its own way: a Fireworks model is keyed
// under fireworks_ai, and was priced at zero under the gateway's "fireworks".
func TestChatCostUnderTheTablesProviderName(t *testing.T) {
	rc := endpointRC("chat", "accounts/fireworks/models/glm-5p3")
	rc.Provider = "fireworks"
	rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 1000, CompletionTokens: 100}}
	priced(t, rc, 1000*1.4e-6+100*4.4e-6)
}

// A Together model is keyed under together_ai, not the gateway's "together".
func TestChatCostUnderTheTablesTogetherName(t *testing.T) {
	rc := endpointRC("chat", "meta-llama/Llama-3.3-70B-Instruct-Turbo")
	rc.Provider = "together"
	rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 1000, CompletionTokens: 100}}
	priced(t, rc, 1100*8.8e-7)
}

// Perplexity's Agent API names models with their vendor's prefix. They are
// priced at Perplexity's rate, not at the vendor's own.
func TestChatCostUnderTheResellersPrice(t *testing.T) {
	for _, tc := range []struct {
		model, provider string
		want            float64
	}{
		{"google/gemini-3.6-flash", "perplexity", 1000*1.5e-6 + 100*7.5e-6},
		{"perplexity/sonar", "perplexity", 1000*2.5e-7 + 100*2.5e-6},
		// The legacy Sonar API names the model bare.
		{"sonar", "perplexity", 1000*1e-6 + 100*1e-6},
		// The vendor's own provider keeps the vendor's price.
		{"google/gemini-3.6-flash", "gemini", 1000*7.5e-7 + 100*3.75e-6},
	} {
		rc := endpointRC("chat", tc.model)
		rc.Provider = tc.provider
		// Gemini 3.6 Flash's price is scheduled by date: these are 2026's.
		rc.StartTime = time.Date(2026, 6, 1, 0, 0, 0, 0, time.UTC)
		rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 1000, CompletionTokens: 100}}
		t.Run(tc.provider+"/"+tc.model, func(t *testing.T) { priced(t, rc, tc.want) })
	}
}

func fmtSscan(s string, v *float64) (int, error) { return fmt.Sscan(s, v) }
