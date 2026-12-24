package modeldb

import (
	"context"
	"math"
	"reflect"
	"strings"
	"testing"
	"time"
)

// A direct call is priced from "<vendor>/<model>". Where the table lists only
// the vendor's plain "<model>", both must have the same price.
func TestVendorEntryKeepsTheListedPrice(t *testing.T) {
	t.Parallel()
	listed, err := parseLiteLLM(liteLLMData)
	if err != nil {
		t.Fatal(err)
	}
	checked := 0
	for _, spec := range frontierModelSpecs {
		for _, id := range append([]string{spec.ID}, spec.Aliases...) {
			plain, ok := listed[id]
			key := spec.Provider + "/" + id
			if _, own := listed[key]; !ok || own || strings.Contains(id, "/") || plain.Provider != spec.Provider {
				continue
			}
			checked++
			if got := BundledModels[key]; got.ID != key || !reflect.DeepEqual(got.Pricing, BundledModels[id].Pricing) {
				t.Errorf("%s: price %+v, want the listed %+v", key, got.Pricing, plain.Pricing)
			}
		}
	}
	if checked < 15 {
		t.Fatalf("checked %d entries, want at least 15", checked)
	}
}

// Prices of https://developers.openai.com/api/docs/pricing.
func TestDirectOpenAICachePrices(t *testing.T) {
	t.Parallel()
	db := New(BundledModels, nil)
	for _, tc := range []struct {
		name, model string
		opts        CostOptions
		want        float64
	}{
		{"cache write", "gpt-6-sol", CostOptions{WriteTokens: 100_000}, 0.25},      // 0.1 * 2.50
		{"cache write", "gpt-6.1-terra", CostOptions{WriteTokens: 100_000}, 0.125}, // 0.1 * 1.25
		{"cache read", "gpt-6.1-sol", CostOptions{ReadTokens: 100_000}, 0.01},      // 0.1 * 0.10
	} {
		p, ok := db.ProviderPricing(tc.model, "openai", "openai")
		if !ok {
			t.Errorf("%s: no price", tc.model)
			continue
		}
		if got := p.Calculate(100_000, 0, tc.opts); math.Abs(got-tc.want) > 1e-9 {
			t.Errorf("%s, %s of 100,000 tokens: cost = %.6f, want %.6f", tc.model, tc.name, got, tc.want)
		}
	}
}

// A fetched price list can price "<model>" anew. The copy of that entry must
// follow it, and an entry that the bundled list states itself must not change.
func TestSync_CopiedVendorEntryFollowsTheFetchedPrice(t *testing.T) {
	const newer = `,"gpt-6-sol":{"litellm_provider":"openai","mode":"chat","input_cost_per_token":4e-6,"output_cost_per_token":2e-5,"cache_creation_input_token_cost":5e-6},` +
		`"claude-opus-5-5":{"litellm_provider":"anthropic","mode":"chat","input_cost_per_token":9e-6,"output_cost_per_token":9e-6}}`
	f := newFakeCatalogue(t, strings.TrimSuffix(catalogueJSON(60, 1e-6), "}")+newer)
	s, ptr, _ := newTestSyncer(f.URL, 100)
	listed := BundledModels["anthropic/claude-opus-5-5"].Pricing
	s.syncOnce(context.Background(), time.Second)

	p, ok := ptr.Load().ProviderPricing("gpt-6-sol", "openai", "openai")
	if !ok {
		t.Fatal("gpt-6-sol: no price")
	}
	if got := p.Calculate(100_000, 0, CostOptions{WriteTokens: 50_000}); math.Abs(got-0.45) > 1e-9 { // 0.05 * 4 + 0.05 * 5
		t.Errorf("gpt-6-sol: cost = %.4f, want 0.4500 from the fetched list", got)
	}
	if p, ok := ptr.Load().ProviderPricing("claude-opus-5-5", "anthropic", "anthropic"); !ok || !reflect.DeepEqual(*p, listed) {
		t.Errorf("claude-opus-5-5: price %+v, want the bundled list's own %+v", p, listed)
	}
}

// A fetched row with an empty name must not price the models of its provider.
func TestSync_RowWithNoNameLeavesOtherPricesAlone(t *testing.T) {
	const unnamed = `,"":{"litellm_provider":"openai","mode":"chat","input_cost_per_token":1,"output_cost_per_token":1}}`
	f := newFakeCatalogue(t, strings.TrimSuffix(catalogueJSON(60, 1e-6), "}")+unnamed)
	s, ptr, _ := newTestSyncer(f.URL, 100)
	s.syncOnce(context.Background(), time.Second)

	for id, want := range map[string]float64{"fetched-7": 1e-6, "gpt-4o": BundledModels["gpt-4o"].Pricing.InputPerToken} {
		if m, ok := ptr.Load().Get(id); !ok || m.Pricing.InputPerToken != want {
			t.Errorf("%s: input price %v, want %v", id, m.Pricing.InputPerToken, want)
		}
	}
}
