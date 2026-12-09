package modeldb

import (
	"math"
	"testing"
)

func TestFrontierCatalogCompletenessAndPricing(t *testing.T) {
	db := New(BundledModels, nil)

	required := []string{
		// OpenAI
		"gpt-5", "gpt-5-mini", "gpt-5-nano",
		"gpt-4.1", "gpt-4.1-mini", "gpt-4.1-nano",
		"gpt-4o", "gpt-4o-mini",
		"o3", "o3-mini", "o4-mini",
		// Anthropic
		"claude-opus-4-5", "claude-sonnet-4-5", "claude-haiku-4-5",
		"claude-3-7-sonnet", "claude-3-5-sonnet", "claude-3-5-haiku",
		// Google
		"gemini-3-pro", "gemini-3-flash",
		"gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.5-flash-lite",
		// DeepSeek
		"deepseek-v4.1-flash-1017", "deepseek-v3", "deepseek-chat", "deepseek-reasoner",
		// xAI
		"grok-4", "grok-3", "grok-3-mini",
		// Meta / Open Weights & Specialized
		"llama-4-maverick", "llama-4-scout", "llama-3.3-70b",
		"mistral-large", "codestral",
		"qwen3-235b", "qwen3-coder",
		"command-a", "sonar-pro", "sonar-reasoning-pro",
	}

	for _, id := range required {
		info, ok := db.Get(id)
		if !ok {
			t.Fatalf("required frontier model %q missing from ModelDB", id)
		}
		if !info.Pricing.HasPricing() {
			t.Errorf("model %q missing verified pricing", id)
		}
		if info.MaxInputTokens <= 0 {
			t.Errorf("model %q missing max_input_tokens", id)
		}
		if info.MaxOutputTokens <= 0 {
			t.Errorf("model %q missing max_output_tokens", id)
		}
		if len(info.FallbackProviders) == 0 {
			t.Errorf("model %q missing fallback_providers", id)
		}
		chain := db.ResolveFallbackChain(id)
		if len(chain) < 2 {
			t.Errorf("model %q fallback chain too short: %v", id, chain)
		}
		cost := info.Pricing.Calculate(1_000_000, 1_000_000, CostOptions{})
		if cost <= 0 || math.IsNaN(cost) || math.IsInf(cost, 0) {
			t.Errorf("model %q invalid 1M/1M cost: %v", id, cost)
		}
	}

	// Verify DeepSeek v4.1 Flash exact pricing and reasoning flag.
	ds, ok := db.Get("deepseek-v4.1-flash-1017")
	if !ok {
		t.Fatal("deepseek-v4.1-flash-1017 missing")
	}
	if !ds.Capabilities.Reasoning || !ds.Capabilities.FunctionCalling {
		t.Errorf("deepseek-v4.1-flash-1017 capabilities mismatch: %+v", ds.Capabilities)
	}
	gotCost := ds.Pricing.Calculate(1_000_000, 1_000_000, CostOptions{})
	if math.Abs(gotCost-0.70) > 1e-6 {
		t.Errorf("deepseek-v4.1-flash-1017 1M/1M cost = %v, want 0.70", gotCost)
	}

	// Verify provider-qualified fallback aliases resolve cleanly.
	for _, qualified := range []string{
		"bedrock/claude-sonnet-4-5",
		"vertex/gemini-3-pro",
		"azure/gpt-5",
		"together/qwen3-235b",
		"fireworks/llama-4-maverick",
		"groq/llama-3.3-70b",
		"deepseek/deepseek-r1",
	} {
		if info, ok := db.Get(qualified); !ok || !info.Pricing.HasPricing() {
			t.Errorf("qualified alias %q missing or unpriced", qualified)
		}
	}

	catalog := FrontierCatalog()
	if len(catalog) < len(required) {
		t.Fatalf("FrontierCatalog len = %d, want >= %d", len(catalog), len(required))
	}
}
