package modeldb

import (
	"math"
	"testing"
)

// The newest models have a price and limits at their makers' own APIs and in the
// big clouds, so that a cost is recorded and a hard budget holds.
func TestTheNewestModelsHaveAPrice(t *testing.T) {
	db := New(BundledModels, nil)
	for _, tc := range []struct {
		provider, table, model string
		short, long            float64 // 1,000 and 300,000 tokens in, 1,000 out
	}{
		{"anthropic", "", "claude-opus-5-6", 0.024, 1.22},
		{"anthropic", "", "claude-opus-5.6", 0.024, 1.22},
		{"anthropic", "", "claude-sonnet-5-6", 0.012, 0.61},
		{"anthropic", "", "claude-sonnet-5.6", 0.012, 0.61},
		{"openai", "", "gpt-6.3-astra", 0.048, 4.86},
		{"azure", "", "gpt-6.3-astra", 0.048, 4.86},
		{"google", "gemini", "gemini-helium", 0.009, 0.4575},
		{"gemini", "gemini", "gemini-helium", 0.009, 0.4575},
		{"vertex", "vertex_ai", "gemini-helium", 0.009, 0.4575},
		{"vertex", "vertex_ai", "claude-opus-5-6", 0.024, 1.22},
		{"bedrock", "", "global.anthropic.claude-opus-5-6", 0.024, 1.22},
		{"mistral", "", "mistral-5-flash", 0.00081, 0.0636},
		{"perplexity", "", "anthropic/claude-opus-5-6", 0.024, 1.22},
		{"perplexity", "", "openai/gpt-6.3-astra", 0.048, 4.86},
	} {
		for in, want := range map[int]float64{1000: tc.short, 300_000: tc.long} {
			got, ok := db.CalculateProviderCost(tc.model, tc.provider, tc.table, in, 1000, CostOptions{})
			if !ok || math.Abs(got-want) > 1e-9 {
				t.Errorf("%s on %s, %d in: %v (%v), want %v", tc.model, tc.provider, in, got, ok, want)
			}
		}
		m, ok := db.ForProvider(tc.provider, tc.model)
		if !ok || m.MaxInputTokens == 0 || m.MaxOutputTokens == 0 {
			t.Errorf("%s on %s has no limits: %+v", tc.model, tc.provider, m)
		}
	}
}
