package modeldb

import (
	"math"
	"regexp"
	"slices"
	"testing"
)

// Anthropic prices a cache write at 1.25 times the input rate for 5 minutes
// and at twice the input rate for an hour, on every model. A direct call is
// priced from the row PriceKey picks, so that row must state both.
func TestClaudeRowsPriceBothCacheWriteLifetimes(t *testing.T) {
	t.Parallel()
	db := New(BundledModels, nil)
	for _, model := range []string{
		"claude-fable-5-2", "claude-fable-5-1", "claude-fable-5",
		"claude-mythos-5-2", "claude-mythos-5-1", "claude-mythos-5",
		"claude-opus-5-5", "claude-opus-5", "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-opus-4-5",
		"claude-sonnet-5-5", "claude-sonnet-5", "claude-sonnet-4-6", "claude-sonnet-4-5",
		"claude-haiku-5-5", "claude-haiku-4-5",
	} {
		row := db.PriceKey(model, "anthropic", "anthropic")
		p, ok := db.ProviderPricing(model, "anthropic", "anthropic")
		if !ok {
			t.Errorf("%s: no price in row %s", model, row)
			continue
		}
		// Haiku 5.5 has a second price list above 100,000 tokens.
		for _, tokens := range []int{10_000, 150_000} {
			input := p.Calculate(tokens, 0, CostOptions{})
			for _, w := range []struct {
				lifetime string
				hour     int
				times    float64
			}{{"5-minute", 0, 1.25}, {"1-hour", tokens, 2}} {
				got := p.Calculate(tokens, 0, CostOptions{WriteTokens: tokens, HourWriteTokens: w.hour}) / input
				if math.Abs(got-w.times) > 1e-9 {
					t.Errorf("%s (row %s), %d tokens: a %s write costs %.3f times the input, want %.2f", model, row, tokens, w.lifetime, got, w.times)
				}
			}
		}
	}
}

// Every Claude that keeps a prompt for an hour, at Anthropic, Bedrock, Vertex AI and Azure,
// has a price for that: twice the input, also above 200,000 tokens.
func TestEveryClaudeThatKeepsAnHourHasItsPrice(t *testing.T) {
	t.Parallel()
	keeps := regexp.MustCompile(`claude-(opus|sonnet|haiku|fable|mythos)-(4-[5-9]|[5-9])|claude-(4-(opus|sonnet)|(opus|sonnet)-4)\b`)
	fiveMinutesOnly := regexp.MustCompile(`anthropic\.claude-(opus|sonnet)-4(-1)?-2025`) // on Bedrock
	checked := 0
	for id, m := range BundledModels {
		if !slices.Contains([]string{"anthropic", "bedrock", "azure", "vertex_ai-anthropic_models"}, m.Provider) || !keeps.MatchString(id) || fiveMinutesOnly.MatchString(id) || m.Pricing.InputPerToken == 0 {
			continue
		}
		checked++
		for _, tokens := range []int{10_000, 250_000} {
			got := m.Pricing.Calculate(tokens, 0, CostOptions{WriteTokens: tokens, HourWriteTokens: tokens}) / m.Pricing.Calculate(tokens, 0, CostOptions{})
			if math.Abs(got-2) > 1e-9 {
				t.Errorf("%s (%s), %d tokens: a 1-hour write costs %.3f times the input, want 2", id, m.Provider, tokens, got)
			}
		}
	}
	if checked < 50 {
		t.Errorf("only %d models looked at", checked)
	}
}

// Haiku 5.5 charges five times as much when the prompt is over 100,000 tokens,
// and cache reads count towards the prompt.
func TestHaikuLongPromptPrice(t *testing.T) {
	t.Parallel()
	p, ok := New(BundledModels, nil).ProviderPricing("claude-haiku-5-5", "anthropic", "anthropic")
	if !ok {
		t.Fatal("no price")
	}
	for _, tc := range []struct {
		prompt, reads, output int
		want                  float64
	}{
		{100_000, 0, 1000, 0.0105},    // 0.1 * 0.10 + 0.001 * 0.50
		{100_001, 0, 1000, 0.0525005}, // 0.100001 * 0.50 + 0.001 * 2.50
		{110_000, 90_000, 0, 0.0145},  // 0.02 * 0.50 + 0.09 * 0.05
	} {
		if got := p.Calculate(tc.prompt, tc.output, CostOptions{ReadTokens: tc.reads}); math.Abs(got-tc.want) > 1e-12 {
			t.Errorf("%d prompt tokens, %d of them read from cache: cost = %.7f, want %.7f", tc.prompt, tc.reads, got, tc.want)
		}
	}
}
