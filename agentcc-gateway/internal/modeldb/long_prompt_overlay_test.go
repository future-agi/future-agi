package modeldb

import (
	"context"
	"fmt"
	"math"
	"strings"
	"testing"
	"time"
)

// A fetched row of Anthropic's that states no price for a long prompt keeps the
// bundled one, as long as its other prices are the same. Other vendors' rows are
// taken as they are.
func TestSync_AnAnthropicRowWithoutALongPromptPriceKeepsTheBundledOne(t *testing.T) {
	const flat = `"input_cost_per_token":1e-7,"output_cost_per_token":5e-7,"cache_creation_input_token_cost":1.25e-7`
	for _, tc := range []struct {
		name, prices string
		want         float64 // 150,000 in, 1,000 out
	}{
		{"states none", flat, 0.0775},
		{"states its own", flat + `,"input_cost_per_token_above_100k_tokens":2e-7,"output_cost_per_token_above_100k_tokens":1e-6`, 0.031},
		{"another input price", strings.Replace(flat, "1e-7", "2e-7", 1), 0.0305},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rows := ""
			for _, id := range []string{"claude-haiku-5-5", "anthropic/claude-haiku-5-5", "claude-haiku-5.5", "anthropic/claude-haiku-5.5"} {
				rows += fmt.Sprintf(`,"%s":{"litellm_provider":"anthropic","mode":"chat",%s}`, id, tc.prices)
			}
			f := newFakeCatalogue(t, strings.TrimSuffix(catalogueJSON(60, 1e-6), "}")+rows+"}")
			s, ptr, _ := newTestSyncer(f.URL, 100)
			s.syncOnce(context.Background(), time.Second)
			for _, model := range []string{"claude-haiku-5-5", "claude-haiku-5.5"} {
				got, ok := ptr.Load().CalculateProviderCost(model, "anthropic", "", 150_000, 1000, CostOptions{})
				if !ok || !closeTo(got, tc.want) {
					t.Errorf("%s: %v (%v), want %v", model, got, ok, tc.want)
				}
			}
		})
	}

	sol := BundledModels["gpt-6.2-sol"]
	if sol == nil || len(sol.Pricing.tiers) == 0 {
		t.Fatal("the bundled gpt-6.2-sol has no price for a long prompt: take another model")
	}
	rows := ""
	for _, id := range []string{"gpt-6.2-sol", "openai/gpt-6.2-sol"} {
		rows += fmt.Sprintf(`,"%s":{"litellm_provider":"openai","mode":"chat","input_cost_per_token":%g,"output_cost_per_token":%g,"cache_creation_input_token_cost":%g}`,
			id, sol.Pricing.InputPerToken, sol.Pricing.OutputPerToken, *sol.Pricing.writeRate)
	}
	f := newFakeCatalogue(t, strings.TrimSuffix(catalogueJSON(60, 1e-6), "}")+rows+"}")
	s, ptr, _ := newTestSyncer(f.URL, 100)
	s.syncOnce(context.Background(), time.Second)
	want := 300_000*sol.Pricing.InputPerToken + 1000*sol.Pricing.OutputPerToken
	if got, _ := ptr.Load().CalculateProviderCost("gpt-6.2-sol", "openai", "", 300_000, 1000, CostOptions{}); !closeTo(got, want) {
		t.Errorf("gpt-6.2-sol: %v, want the fetched row's %v", got, want)
	}
}

// A price step that states a cache write and no one-hour one: such a write is counted at
// the step's price, not at the lower one-hour price of a short prompt. A one-hour price
// that is higher than the step's write stays.
func TestAPriceStepWithoutAnHourWriteTakesItsOwnWrite(t *testing.T) {
	const writes = 210_000
	stepWrite, short, high := 7.5e-6, 6e-6, 9e-6
	row := func(hour *float64) PricingInfo {
		write := 3.75e-6
		return PricingInfo{InputPerToken: 3e-6, OutputPerToken: 1.5e-5, writeRate: &write, hourWriteRate: hour,
			tiers: []promptTier{{Range: [2]float64{200_000, math.Inf(1)}, Write: &stepWrite}}}
	}
	for _, tc := range []struct {
		name string
		hour *float64
		in   int
		want float64 // per token written
	}{
		{"a short prompt", &short, 150_000, short},
		{"a long prompt", &short, writes, stepWrite},
		{"a long prompt, the one-hour price is higher", &high, writes, high},
		{"no one-hour price", nil, writes, stepWrite},
	} {
		if got := row(tc.hour).Calculate(tc.in, 0, CostOptions{WriteTokens: tc.in, HourWriteTokens: tc.in}); !closeTo(got, float64(tc.in)*tc.want) {
			t.Errorf("%s: %v, want %v", tc.name, got, float64(tc.in)*tc.want)
		}
	}
}
