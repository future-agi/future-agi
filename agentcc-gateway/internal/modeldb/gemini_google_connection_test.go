package modeldb

import (
	"context"
	"strings"
	"testing"
	"time"
)

// A connection to Google's Gemini API is known by its id, "google" or "gemini",
// or by the price table it states, and a request may name the model with
// "google/". Each is charged the "gemini/" row, at every tier and with no dearer
// step for a long prompt. Vertex AI's price is its own.
func TestGemini25ProCostsTheSameOnAGoogleConnection(t *testing.T) {
	db := New(BundledModels, nil)
	for _, call := range []struct{ provider, table, model string }{
		{"google", "", "gemini-2.5-pro"},
		{"google", "gemini", "gemini-2.5-pro"},
		{"google", "", "google/gemini-2.5-pro"},
		{"gemini", "", "google/gemini-2.5-pro"},
		{"gemini", "", "gemini-2.5-pro"},
		{"my-gemini", "gemini", "gemini-2.5-pro"},
		{"my-gemini", "gemini", "google/gemini-2.5-pro"},
	} {
		for _, tc := range []struct {
			name    string
			in, out int
			opts    CostOptions
			want    float64
		}{
			{"a short prompt", 100_000, 1_000, CostOptions{}, 0.1575},
			{"a long prompt", 300_000, 1_000, CostOptions{}, 0.4575},
			{"cache reads", 100_000, 0, CostOptions{ReadTokens: 100_000}, 0.015},
			{"batch", 100_000, 1_000, CostOptions{Batch: true}, 0.07875},
			{"flex", 100_000, 1_000, CostOptions{ServiceTier: TierFlex}, 0.07875},
			{"priority", 100_000, 1_000, CostOptions{ServiceTier: TierPriority}, 0.2835},
		} {
			got, ok := db.CalculateProviderCost(call.model, call.provider, call.table, tc.in, tc.out, tc.opts)
			if !ok || !sameUSD(got, tc.want) {
				t.Errorf("%s on %q, %s: $%v (%v), want $%v", call.model, call.provider, tc.name, got, ok, tc.want)
			}
		}
	}
	got, ok := db.CalculateProviderCost("gemini-2.5-pro", "vertex", "", 100_000, 1_000, CostOptions{})
	if !ok || !sameUSD(got, 0.135) {
		t.Errorf("gemini-2.5-pro on vertex: $%v (%v), want $0.135", got, ok)
	}
}

// "google/gemini-2.5-pro" is also Vertex AI's name for the model, and
// resellers'. A connection that is not known to reach the Gemini API keeps the
// price that the entry under that name states.
func TestGemini25ProKeepsItsPriceOnOtherConnections(t *testing.T) {
	db := New(BundledModels, nil)
	for _, provider := range []string{"vertex_ai_global", "my-vertex", "my-proxy"} {
		prices, ok := db.PricesAt(provider, "google/gemini-2.5-pro", Now())
		if !ok || !sameUSD(prices.Card.Prompt*1e6, 1.25) || !sameUSD(prices.Card.Completion*1e6, 10) {
			t.Errorf("%s: $%v / $%v (%v), want $1.25 / $10", provider, prices.Card.Prompt*1e6, prices.Card.Completion*1e6, ok)
		}
	}
	for _, c := range []struct{ provider, table string }{
		{"vertex", "vertex_ai"}, {"vertex_ai_global", "vertex_ai"}, {"my-vertex", "vertex_ai"},
		{"google", "vertex_ai"}, {"my-proxy", ""},
	} {
		for _, model := range []string{"gemini-2.5-pro", "google/gemini-2.5-pro"} {
			if key := db.PriceKey(model, c.provider, c.table); c.provider != "google" && key == "gemini/gemini-2.5-pro" {
				t.Errorf("%s on %q (%q) reads %s", model, c.provider, c.table, key)
			}
		}
	}
}

// A price that the operator sets for a connection's model stands.
func TestGemini25ProOperatorPriceStandsOnAGoogleConnection(t *testing.T) {
	in, out := 3e-6, 9e-6
	db := New(BundledModels, map[string]ModelOverride{
		"google/gemini-2.5-pro": {Pricing: &PricingOverride{InputPerToken: &in, OutputPerToken: &out}},
	})
	for _, model := range []string{"gemini-2.5-pro", "google/gemini-2.5-pro"} {
		got, ok := db.CalculateProviderCost(model, "google", "", 100_000, 1_000, CostOptions{})
		if !ok || !sameUSD(got, 0.309) {
			t.Errorf("%s: $%v (%v), want $0.309", model, got, ok)
		}
	}
}

// A list that the gateway fetches with another price for the "gemini/" row
// moves a "google" connection with it.
func TestSync_AGoogleConnectionFollowsTheFetchedGeminiRow(t *testing.T) {
	row := `,"gemini/gemini-2.5-pro":{"litellm_provider":"gemini","mode":"chat","input_cost_per_token":2e-6,"output_cost_per_token":8e-6}}`
	f := newFakeCatalogue(t, strings.TrimSuffix(catalogueJSON(60, 1e-6), "}")+row)
	s, ptr, _ := newTestSyncer(f.URL, 100)
	s.syncOnce(context.Background(), time.Second)
	for provider, table := range map[string]string{"google": "", "gemini": "", "my-gemini": "gemini"} {
		got, ok := ptr.Load().CalculateProviderCost("gemini-2.5-pro", provider, table, 100_000, 1_000, CostOptions{})
		if !ok || !sameUSD(got, 0.208) {
			t.Errorf("%s: $%v (%v), want $0.208", provider, got, ok)
		}
	}
}

// The catalogue lists the model under Google, at Google's price.
func TestFrontierCatalogShowsGemini25ProAtTheGeminiRowsPrice(t *testing.T) {
	for _, m := range FrontierCatalog() {
		if m.ID != "gemini-2.5-pro" {
			continue
		}
		p := m.Pricing
		if !sameUSD(p.InputPerMTok(), 1.5) || !sameUSD(p.OutputPerMTok(), 7.5) || !sameUSD(p.CachedInputPerToken*1e6, 0.15) {
			t.Errorf("gemini-2.5-pro by %s: %v / %v / %v", m.Provider, p.InputPerMTok(), p.CachedInputPerToken*1e6, p.OutputPerMTok())
		}
		return
	}
	t.Fatal("gemini-2.5-pro is not in the catalogue")
}
