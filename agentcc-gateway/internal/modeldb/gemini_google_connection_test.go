package modeldb

import (
	"context"
	"strings"
	"testing"
	"time"
)

// A connection to Google's Gemini API has the id "google" or "gemini", and a
// request may name the model with "google/". Each is charged the "gemini/" row,
// at every tier and with no dearer step for a long prompt. Vertex AI's price is
// its own.
func TestGemini25ProCostsTheSameOnAGoogleConnection(t *testing.T) {
	db := New(BundledModels, nil)
	for _, call := range []struct{ provider, table, model string }{
		{"google", "", "gemini-2.5-pro"},
		{"google", "gemini", "gemini-2.5-pro"},
		{"google", "", "google/gemini-2.5-pro"},
		{"gemini", "", "google/gemini-2.5-pro"},
		{"gemini", "", "gemini-2.5-pro"},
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

// Vertex AI spells the model "google/gemini-2.5-pro". Its calls keep its own
// price, long-prompt step included, also where the list price lends the rest.
func TestAVertexConnectionNamingGoogleGemini25ProPaysVertexsPrice(t *testing.T) {
	db := New(BundledModels, nil)
	for _, provider := range []string{"vertex", "vertex_ai", "vertex_ai_global"} {
		for name, lookup := range map[string]*ModelDB{"own price": db, "list price": db.WithListPrices()} {
			for _, tc := range []struct {
				in   int
				opts CostOptions
				want float64
			}{
				{100_000, CostOptions{}, 0.135},
				{300_000, CostOptions{}, 0.765},
				{100_000, CostOptions{ReadTokens: 100_000}, 0.0225},
			} {
				got, ok := lookup.CalculateProviderCost("google/gemini-2.5-pro", provider, "", tc.in, 1_000, tc.opts)
				if !ok || !sameUSD(got, tc.want) {
					t.Errorf("%s, %s, %d tokens: $%v (%v), want $%v", provider, name, tc.in, got, ok, tc.want)
				}
			}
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
	for _, provider := range []string{"google", "gemini"} {
		got, ok := ptr.Load().CalculateProviderCost("gemini-2.5-pro", provider, "", 100_000, 1_000, CostOptions{})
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
