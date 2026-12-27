package modeldb

import (
	"math"
	"testing"
	"time"
)

func TestFrontierModelsBundledCompletenessAndPricing(t *testing.T) {
	db := New(BundledModels, nil)

	required := []string{
		// OpenAI (Dec-2026 flagships + legacy)
		"gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-sol", "gpt-6-sol",
		"gpt-5", "gpt-5-mini", "gpt-5-nano",
		"gpt-4.1", "gpt-4.1-mini", "gpt-4.1-nano",
		"gpt-4o", "gpt-4o-mini",
		"o3", "o3-mini", "o4-mini",
		// Anthropic (Dec-2026 flagships + previous gen)
		"claude-opus-5-6", "claude-sonnet-5-6",
		"claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5",
		"claude-fable-5-2", "claude-mythos-5-2",
		"claude-opus-4-5", "claude-sonnet-4-5", "claude-haiku-4-5",
		"claude-3-7-sonnet", "claude-3-5-sonnet", "claude-3-5-haiku",
		// Google (Dec-2026 flagships + previous gen)
		"gemini-helium", "gemini-4-carbon", "gemini-4-argon", "gemini-4-neon", "gemini-4-hydrogen",
		"gemini-3-pro", "gemini-3-flash",
		"gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.5-flash-lite",
		// DeepSeek
		"deepseek-v4.1-flash-1017", "deepseek-v3", "deepseek-chat", "deepseek-reasoner",
		// xAI
		"grok-4.7", "grok-4", "grok-3", "grok-3-mini",
		// Meta / Open Weights & Specialized
		"llama-4-maverick", "llama-4-scout", "llama-3.3-70b",
		"mistral-large-4-0", "mistral-large", "codestral",
		"qwen4-max", "glm-5.4", "minimax-m4", "muse-ember",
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

	// Verify DeepSeek v4.1 Flash audited Dec-2026 pricing, 1M context, and vision/reasoning flags.
	ds, ok := db.Get("deepseek-v4.1-flash-1017")
	if !ok {
		t.Fatal("deepseek-v4.1-flash-1017 missing")
	}
	if !ds.Capabilities.Reasoning || !ds.Capabilities.FunctionCalling || !ds.Capabilities.Vision {
		t.Errorf("deepseek-v4.1-flash-1017 capabilities mismatch: %+v", ds.Capabilities)
	}
	if ds.MaxInputTokens != 1048576 {
		t.Errorf("deepseek-v4.1-flash-1017 max_input_tokens = %d, want 1048576", ds.MaxInputTokens)
	}
	gotCost := ds.Pricing.Calculate(1_000_000, 1_000_000, CostOptions{})
	if math.Abs(gotCost-1.50) > 1e-6 {
		t.Errorf("deepseek-v4.1-flash-1017 1M/1M cost = %v, want 1.50", gotCost)
	}

	// Verify audited price & context/capability corrections on litellm.json entries.
	priceChecks := []struct {
		id              string
		inPerM, outPerM float64
		minCtx          int
	}{
		{"gpt-6.3-astra", 8.00, 40.00, 922000},
		{"gpt-6.2-sol", 2.00, 10.00, 922000},
		{"gpt-6.2-astra", 8.00, 40.00, 922000},
		{"gpt-5.6-sol", 5.00, 30.00, 922000},
		{"claude-opus-5-6", 4.00, 20.00, 1000000},
		{"claude-opus-5.6", 4.00, 20.00, 1000000},
		{"claude-sonnet-5-6", 2.00, 10.00, 1000000},
		{"claude-opus-5-5", 4.00, 20.00, 1000000},
		{"claude-opus-5.5", 4.00, 20.00, 1000000},
		{"claude-fable-5-2", 8.00, 40.00, 1000000},
		{"gemini/gemini-4-argon", 4.00, 20.00, 1048576},
		{"gemini/gemini-4-neon", 3.00, 15.00, 1048576},
		{"gemini/gemini-4-hydrogen", 1.50, 7.50, 1048576},
		{"gemini/gemini-helium", 1.50, 7.50, 1048576},
		{"gemini/gemini-4-carbon", 4.00, 20.00, 1048576},
		{"dashscope/qwen3.8-flash", 0.15, 0.47, 991808},
		{"dashscope/qwen4-max", 1.50, 4.50, 991808},
		{"mistral/mistral-large-4-0", 0.70, 2.10, 1048576},
		{"zai/glm-5.4", 1.40, 4.40, 1000000},
		{"minimax/minimax-m4", 0.80, 3.10, 1000000},
		{"meta/muse-ember", 0.10, 0.50, 1048576},
	}
	for _, pc := range priceChecks {
		m, ok := db.Get(pc.id)
		if !ok {
			t.Errorf("expected model %q to exist in ModelDB", pc.id)
			continue
		}
		if math.Abs(m.Pricing.InputPerMTok()-pc.inPerM) > 1e-4 || math.Abs(m.Pricing.OutputPerMTok()-pc.outPerM) > 1e-4 {
			t.Errorf("%s pricing = %.4f/%.4f, want %.4f/%.4f", pc.id, m.Pricing.InputPerMTok(), m.Pricing.OutputPerMTok(), pc.inPerM, pc.outPerM)
		}
		if m.MaxInputTokens < pc.minCtx {
			t.Errorf("%s max_input_tokens = %d, want >= %d", pc.id, m.MaxInputTokens, pc.minCtx)
		}
	}

	// Verify context & capability fixes on Gemini image/omni models.
	if m, ok := db.Get("gemini/gemini-omni-1.1-flash"); !ok || m.MaxInputTokens != 131072 {
		t.Errorf("gemini/gemini-omni-1.1-flash max_input_tokens = %v (ok=%v), want 131072", m, ok)
	}
	if m, ok := db.Get("gemini/gemini-nano-banana-2.1"); !ok || m.MaxInputTokens != 131072 || m.Capabilities.FunctionCalling {
		t.Errorf("gemini/gemini-nano-banana-2.1 = %+v (ok=%v), want 131072 and no FunctionCalling", m, ok)
	}
	if m, ok := db.Get("gemini/gemini-3-pro-image"); !ok || m.MaxInputTokens != 65536 || m.Capabilities.FunctionCalling {
		t.Errorf("gemini/gemini-3-pro-image = %+v (ok=%v), want 65536 and no FunctionCalling", m, ok)
	}

	// Verify deprecated legacy entries carry deprecation_date in FrontierCatalog.
	catByID := map[string]*ModelInfo{}
	for _, item := range FrontierCatalog() {
		catByID[item.ID] = item
	}
	for _, depID := range []string{"gemini-2.5-pro", "gemini-2.5-flash", "gpt-5", "o3"} {
		if catByID[depID] == nil || catByID[depID].DeprecationDate == "" {
			t.Errorf("FrontierCatalog[%q] missing deprecation_date", depID)
		}
	}

	// Verify primary provider-qualified aliases resolve cleanly and fallback
	// chains remain available via ResolveFallbackChain without synthesizing
	// unsourced third-party prices.
	for _, qualified := range []string{
		"anthropic/claude-sonnet-4-5",
		"gemini/gemini-3-pro",
		"openai/gpt-5",
		"deepseek/deepseek-r1",
	} {
		if info, ok := db.Get(qualified); !ok || !info.Pricing.HasPricing() {
			t.Errorf("primary qualified alias %q missing or unpriced", qualified)
		}
	}
	// Unsourced fallback aliases must NOT inherit first-party prices.
	rawLite, err := parseLiteLLM(liteLLMData)
	if err != nil {
		t.Fatalf("parseLiteLLM: %v", err)
	}
	for _, alias := range []string{"openrouter/grok-4", "azure/grok-4"} {
		if _, inLite := rawLite[alias]; !inLite {
			if info, ok := BundledModels[alias]; ok && info.Pricing.HasPricing() {
				t.Errorf("fallback alias %q inherited unsourced pricing %+v", alias, info.Pricing)
			}
		}
	}
	for _, spec := range frontierModelSpecs {
		for _, fb := range spec.FallbackProviders {
			alias := fb + "/" + spec.ID
			if _, inLite := rawLite[alias]; fb == spec.Provider || inLite {
				continue
			}
			if info, ok := BundledModels[alias]; ok && info.Pricing.HasPricing() {
				t.Errorf("fallback alias %q inherited unsourced pricing %+v", alias, info.Pricing)
			}
		}
	}

	catalog := FrontierCatalog()
	if len(catalog) < len(required) {
		t.Fatalf("FrontierCatalog len = %d, want >= %d", len(catalog), len(required))
	}
}

// TestModelDBBundledFreshnessAndFrontierAgreement is the CI gate for OME-1479:
// 1) Fails when bundled litellm.json exceeds BundledPricingMaxAge against real wall clock (and verifies clock-injected expiry fails).
// 2) Fails when any FrontierModelSpec disagrees with its matching raw litellm.json entry on pricing (>1%), context window, or vision capability.
func TestModelDBBundledFreshnessAndFrontierAgreement(t *testing.T) {
	if err := CheckBundledPricingFreshness(time.Now().UTC()); err != nil {
		t.Fatalf("bundled pricing freshness gate failed: %v", err)
	}
	staleClock := time.Date(2027, 4, 1, 0, 0, 0, 0, time.UTC)
	if err := CheckBundledPricingFreshness(staleClock); err == nil {
		t.Fatalf("expected CheckBundledPricingFreshness(%s) to fail as stale", staleClock.Format(time.DateOnly))
	}

	rawModels, err := parseLiteLLM(liteLLMData)
	if err != nil {
		t.Fatalf("parseLiteLLM(liteLLMData): %v", err)
	}

	checked := 0
	for _, spec := range frontierModelSpecs {
		m, ok := rawModels[spec.ID]
		if !ok && spec.Provider != "" {
			m, ok = rawModels[spec.Provider+"/"+spec.ID]
		}
		if !ok || m == nil {
			continue
		}
		checked++
		if spec.InputPerMTok > 0 && m.Pricing.InputPerToken > 0 {
			gotIn := m.Pricing.InputPerMTok()
			if math.Abs(gotIn-spec.InputPerMTok)/spec.InputPerMTok > 0.01 {
				t.Errorf("frontier spec %q input price %.4f disagrees with litellm.json %.4f (>1%%)", spec.ID, spec.InputPerMTok, gotIn)
			}
		}
		if spec.OutputPerMTok > 0 && m.Pricing.OutputPerToken > 0 {
			gotOut := m.Pricing.OutputPerMTok()
			if math.Abs(gotOut-spec.OutputPerMTok)/spec.OutputPerMTok > 0.01 {
				t.Errorf("frontier spec %q output price %.4f disagrees with litellm.json %.4f (>1%%)", spec.ID, spec.OutputPerMTok, gotOut)
			}
		}
		if spec.MaxInputTokens > 0 && m.MaxInputTokens > 0 && m.MaxInputTokens != spec.MaxInputTokens {
			t.Errorf("frontier spec %q max_input_tokens=%d disagrees with litellm.json %d", spec.ID, spec.MaxInputTokens, m.MaxInputTokens)
		}
		if !m.Capabilities.VisionUnstated && m.Capabilities.Vision != spec.Capabilities.Vision {
			t.Errorf("frontier spec %q vision=%v disagrees with litellm.json vision=%v", spec.ID, spec.Capabilities.Vision, m.Capabilities.Vision)
		}
	}
	if checked < 20 {
		t.Fatalf("expected >=20 frontier specs matched against litellm.json, got %d", checked)
	}
}

func TestFrontierCatalogDeprecationsAndUnsourcedFallbackIsolation(t *testing.T) {
	db := New(BundledModels, nil)

	wantDeprecated := map[string]string{
		"gpt-5":             "2026-12-11",
		"gpt-5-mini":        "2026-12-11",
		"gpt-5-nano":        "2026-12-11",
		"o3":                "2026-12-11",
		"o3-mini":           "2026-10-23",
		"grok-4":            "2026-05-15",
		"grok-3":            "2026-05-15",
		"grok-3-mini":       "2026-02-28",
		"claude-3-7-sonnet": "2026-02-19",
		"claude-3-5-sonnet": "2025-10-01",
		"claude-3-5-haiku":  "2025-10-01",
		"gemini-2.5-pro":    "2026-10-20",
	}
	byID := make(map[string]*ModelInfo)
	for _, item := range FrontierCatalog() {
		byID[item.ID] = item
	}
	for _, currentID := range []string{"gpt-6-luna", "gpt-6.1-terra", "gpt-5.4", "gpt-5.4-mini", "gpt-6.2-sol", "claude-opus-5-5", "claude-fable-5-2", "claude-mythos-5-2", "gemini-4-argon", "grok-4.7"} {
		item, ok := byID[currentID]
		if !ok || !item.Pricing.HasPricing() {
			t.Errorf("FrontierCatalog[%q] missing or unpriced", currentID)
		} else if item.DeprecationDate != "" {
			t.Errorf("FrontierCatalog[%q] unexpectedly deprecated (%q)", currentID, item.DeprecationDate)
		}
	}
	for id, wantDate := range wantDeprecated {
		item, ok := byID[id]
		if !ok {
			t.Errorf("FrontierCatalog[%q] missing", id)
			continue
		}
		if item.DeprecationDate != wantDate {
			t.Errorf("FrontierCatalog[%q].DeprecationDate = %q, want %q", id, item.DeprecationDate, wantDate)
		}
	}

	// CalculateProviderCost must refuse unsourced cross-vendor fallback pricing
	// while keeping exact 0%% catalog pricing on the vendor or reseller own entry.
	for _, tc := range []struct{ model, provider string }{
		{"grok-4", "azure"},
		{"grok-4", "openrouter"},
		{"openrouter/grok-4", "openrouter"},
		{"xai/grok-4", "openrouter"},
		{"claude-sonnet-4.5", "azure"},
		{"claude-sonnet-4-5", "bedrock"},
	} {
		if cost, ok := db.CalculateProviderCost(tc.model, tc.provider, "", 1_000_000, 1_000_000, CostOptions{}); ok || cost != 0 {
			t.Errorf("CalculateProviderCost(%q, %q) = (%v, %t), want unpriced cross-vendor fallback", tc.model, tc.provider, cost, ok)
		}
	}
	for _, tc := range []struct {
		model, provider string
		wantCost        float64
	}{
		{"xai/grok-4", "xai", 0.0375},
		{"grok-4", "xai", 0.0375},
		{"x-ai/grok-4", "openrouter", 0.18},
		{"claude-sonnet-4.5", "anthropic", 0.18},
	} {
		if cost, ok := db.CalculateProviderCost(tc.model, tc.provider, "", 10_000, 10_000, CostOptions{}); !ok || math.Abs(cost-tc.wantCost) > 1e-6 {
			t.Errorf("CalculateProviderCost(%q, %q) = (%v, %t), want %v", tc.model, tc.provider, cost, ok, tc.wantCost)
		}
	}
}
