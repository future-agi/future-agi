package modeldb

import (
	"math"
	"testing"
)

// Calls at prices the vendors list, read on 2026-12-23.
func TestBundledPricesMatchTheVendorsPage(t *testing.T) {
	db := New(BundledModels, nil)
	for _, tc := range []struct {
		name, provider, model string
		in, out               int
		opts                  CostOptions
		want                  float64
	}{
		// https://developers.openai.com/api/docs/pricing
		{"a prompt over 272k tokens", "openai", "gpt-5.4", 300_000, 1_000, CostOptions{}, 1.5225},
		{"a 30-minute cache write", "openai", "gpt-6-sol", 1_000, 0, CostOptions{WriteTokens: 1_000}, 0.0025},
		{"a 12-hour cache write", "openai", "gpt-6-sol", 1_000, 0, CostOptions{WriteTokens: 1_000, HourWriteTokens: 1_000}, 0.005},
		{"a 12-hour cache write over 272k tokens", "openai", "gpt-6-sol", 300_000, 0, CostOptions{WriteTokens: 300_000, HourWriteTokens: 300_000}, 3},
		// https://docs.mistral.ai/models/mistral-large-4-0
		{"Mistral's newest large model", "mistral", "mistral-large-latest", 1_000_000, 1_000_000, CostOptions{}, 2.8},
		{"its other name", "mistral", "mistral-large", 1_000_000, 1_000_000, CostOptions{}, 2.8},
		{"its cache reads", "mistral", "mistral-large-latest", 1_000_000, 0, CostOptions{ReadTokens: 1_000_000}, 0.07},
		{"the older large model by its own name", "mistral", "mistral-large-2512", 1_000_000, 1_000_000, CostOptions{}, 2},
		{"the older model's cache reads", "mistral", "mistral-large-2512", 1_000_000, 0, CostOptions{ReadTokens: 1_000_000}, 0.05},
		{"with no provider named", "", "mistral-large-latest", 1_000_000, 1_000_000, CostOptions{}, 2.8},
	} {
		price, ok := db.ProviderPricing(tc.model, tc.provider, "")
		if !ok {
			t.Errorf("%s: %s is not listed", tc.name, tc.model)
			continue
		}
		if got := price.Calculate(tc.in, tc.out, tc.opts); math.Abs(got-tc.want) > 1e-9 {
			t.Errorf("%s: %s costs $%v, want $%v", tc.name, tc.model, got, tc.want)
		}
	}
}
