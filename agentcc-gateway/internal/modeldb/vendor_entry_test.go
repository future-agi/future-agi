package modeldb

import (
	"math"
	"reflect"
	"strings"
	"testing"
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
