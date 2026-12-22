package modeldb

import (
	"math"
	"testing"
)

func float64Ptr(v float64) *float64 { return &v }

func TestDottedBedrockInferenceProfilePrefersFullProfilePrice(t *testing.T) {
	t.Parallel()

	const (
		dashedARN       = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-haiku-4-5-20251001-v1:0"
		dottedARN       = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-haiku-4.5-20251001-v1:0"
		dashedPrefixed  = "bedrock/" + dashedARN
		dottedPrefixed  = "bedrock/" + dottedARN
		regionalDashed  = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
		regionalInRate  = 1e-6
		regionalOutRate = 5e-6
		profileInRate   = 9e-6
		profileOutRate  = 45e-6
		prefixedInRate  = 8e-6
		prefixedOutRate = 40e-6
	)

	base := map[string]*ModelInfo{
		regionalDashed: {
			ID:       regionalDashed,
			Provider: "bedrock",
			Mode:     ModeChat,
			Pricing: PricingInfo{
				InputPerToken:       regionalInRate,
				OutputPerToken:      regionalOutRate,
				CachedInputPerToken: 1e-7,
			},
		},
	}

	t.Run("bare full-profile override beats regional fallback", func(t *testing.T) {
		t.Parallel()
		db := New(base, map[string]ModelOverride{
			dashedARN: {
				Provider: "bedrock",
				Pricing: &PricingOverride{
					InputPerToken:  float64Ptr(profileInRate),
					OutputPerToken: float64Ptr(profileOutRate),
				},
			},
		})
		for _, model := range []string{dottedARN, dottedPrefixed} {
			p, ok := db.ProviderPricing(model, "bedrock", "")
			if !ok {
				t.Fatalf("ProviderPricing(%q, bedrock) = not found, want full profile override", model)
			}
			if math.Abs(p.InputPerToken-profileInRate) > 1e-12 || math.Abs(p.OutputPerToken-profileOutRate) > 1e-12 {
				t.Errorf("ProviderPricing(%q, bedrock) = (%g, %g), want full profile (%g, %g)",
					model, p.InputPerToken, p.OutputPerToken, profileInRate, profileOutRate)
			}
		}
		if p, ok := db.GetPricing(dottedARN); !ok || math.Abs(p.InputPerToken-profileInRate) > 1e-12 {
			t.Errorf("GetPricing(%q) = (%v, %t), want full profile input rate %g", dottedARN, p, ok, profileInRate)
		}
	})

	t.Run("bedrock-prefixed full-profile override beats regional fallback", func(t *testing.T) {
		t.Parallel()
		db := New(base, map[string]ModelOverride{
			dashedPrefixed: {
				Provider: "bedrock",
				Pricing: &PricingOverride{
					InputPerToken:  float64Ptr(prefixedInRate),
					OutputPerToken: float64Ptr(prefixedOutRate),
				},
			},
		})
		for _, model := range []string{dottedARN, dottedPrefixed} {
			p, ok := db.ProviderPricing(model, "bedrock", "")
			if !ok {
				t.Fatalf("ProviderPricing(%q, bedrock) = not found, want prefixed full profile override", model)
			}
			if math.Abs(p.InputPerToken-prefixedInRate) > 1e-12 || math.Abs(p.OutputPerToken-prefixedOutRate) > 1e-12 {
				t.Errorf("ProviderPricing(%q, bedrock) = (%g, %g), want prefixed profile (%g, %g)",
					model, p.InputPerToken, p.OutputPerToken, prefixedInRate, prefixedOutRate)
			}
		}
	})

	t.Run("bundled full-profile entry enforces provider sourcing", func(t *testing.T) {
		t.Parallel()
		withFull := map[string]*ModelInfo{
			regionalDashed: base[regionalDashed],
			dashedARN: {
				ID:       dashedARN,
				Provider: "bedrock",
				Mode:     ModeChat,
				Pricing: PricingInfo{
					InputPerToken:  profileInRate,
					OutputPerToken: profileOutRate,
				},
			},
		}
		db := New(withFull, nil)
		if p, ok := db.ProviderPricing(dottedARN, "bedrock", ""); !ok || math.Abs(p.InputPerToken-profileInRate) > 1e-12 {
			t.Fatalf("ProviderPricing(%q, bedrock) = (%v, %t), want %g", dottedARN, p, ok, profileInRate)
		}
		if p, ok := db.ProviderPricing(dottedARN, "anthropic", ""); ok {
			t.Fatalf("ProviderPricing(%q, anthropic) = %+v, want unsourced refusal", dottedARN, p)
		}
	})

	t.Run("without full-profile entry still falls back to regional bedrock entry", func(t *testing.T) {
		t.Parallel()
		db := New(base, nil)
		for _, model := range []string{dottedARN, dottedPrefixed} {
			p, ok := db.ProviderPricing(model, "bedrock", "")
			if !ok {
				t.Fatalf("ProviderPricing(%q, bedrock) = not found, want regional fallback", model)
			}
			if math.Abs(p.InputPerToken-regionalInRate) > 1e-12 || math.Abs(p.OutputPerToken-regionalOutRate) > 1e-12 {
				t.Errorf("ProviderPricing(%q, bedrock) = (%g, %g), want regional (%g, %g)",
					model, p.InputPerToken, p.OutputPerToken, regionalInRate, regionalOutRate)
			}
		}
		if p, ok := db.ProviderPricing(dottedARN, "anthropic", ""); ok {
			t.Fatalf("ProviderPricing(%q, anthropic) = %+v, want unsourced refusal", dottedARN, p)
		}
	})
}

func TestDottedClaudeVersionSeparatorPriceChange(t *testing.T) {
	t.Parallel()

	t.Run("distinct price on dotted vs dashed spelling is preserved", func(t *testing.T) {
		t.Parallel()
		db := New(map[string]*ModelInfo{
			"anthropic/claude-sonnet-4-5": {
				ID:       "anthropic/claude-sonnet-4-5",
				Provider: "anthropic",
				Mode:     ModeChat,
				Pricing:  PricingInfo{InputPerToken: 3e-6, OutputPerToken: 15e-6},
			},
			"anthropic/claude-sonnet-4.5": {
				ID:       "anthropic/claude-sonnet-4.5",
				Provider: "anthropic",
				Mode:     ModeChat,
				Pricing:  PricingInfo{InputPerToken: 7e-6, OutputPerToken: 35e-6},
			},
			"vertex_ai/claude-sonnet-4-5": {
				ID:       "vertex_ai/claude-sonnet-4-5",
				Provider: "vertex_ai",
				Mode:     ModeChat,
				Pricing:  PricingInfo{InputPerToken: 3e-6, OutputPerToken: 15e-6},
			},
			"vertex_ai/claude-sonnet-4.5": {
				ID:       "vertex_ai/claude-sonnet-4.5",
				Provider: "vertex_ai",
				Mode:     ModeChat,
				Pricing:  PricingInfo{InputPerToken: 6e-6, OutputPerToken: 30e-6},
			},
		}, nil)

		dashedCost, ok := db.CalculateProviderCost("claude-sonnet-4-5", "anthropic", "", 100_000, 10_000, CostOptions{})
		if !ok {
			t.Fatal("dashed anthropic cost missing")
		}
		dottedCost, ok := db.CalculateProviderCost("claude-sonnet-4.5", "anthropic", "", 100_000, 10_000, CostOptions{})
		if !ok {
			t.Fatal("dotted anthropic cost missing")
		}
		if math.Abs(dashedCost-0.45) > 1e-9 || math.Abs(dottedCost-1.05) > 1e-9 {
			t.Fatalf("anthropic costs: dashed=%.6f (want 0.450000), dotted=%.6f (want 1.050000)", dashedCost, dottedCost)
		}
		if dashedCost == dottedCost {
			t.Fatalf("version-separator price difference was masked: both %.6f", dashedCost)
		}

		for _, provider := range []string{"vertex", "vertex_ai"} {
			vDashed, ok := db.CalculateProviderCost("claude-sonnet-4-5", provider, "", 100_000, 10_000, CostOptions{})
			if !ok {
				t.Fatalf("dashed %s cost missing", provider)
			}
			vDotted, ok := db.CalculateProviderCost("claude-sonnet-4.5", provider, "", 100_000, 10_000, CostOptions{})
			if !ok {
				t.Fatalf("dotted %s cost missing", provider)
			}
			if math.Abs(vDashed-0.45) > 1e-9 || math.Abs(vDotted-0.90) > 1e-9 {
				t.Errorf("%s costs: dashed=%.6f (want 0.450000), dotted=%.6f (want 0.900000)", provider, vDashed, vDotted)
			}
		}
	})

	t.Run("bare dashed override applies equally to dotted spelling", func(t *testing.T) {
		t.Parallel()
		db := New(BundledModels, map[string]ModelOverride{
			"claude-sonnet-4-5": {
				Pricing: &PricingOverride{
					InputPerToken:  float64Ptr(9e-6),
					OutputPerToken: float64Ptr(45e-6),
				},
			},
		})
		dashedCost, ok := db.CalculateProviderCost("claude-sonnet-4-5", "anthropic", "", 100_000, 10_000, CostOptions{})
		if !ok {
			t.Fatal("dashed cost missing")
		}
		dottedCost, ok := db.CalculateProviderCost("claude-sonnet-4.5", "anthropic", "", 100_000, 10_000, CostOptions{})
		if !ok {
			t.Fatal("dotted cost missing")
		}
		const want = 1.35 // 0.1 * 9 + 0.01 * 45
		if math.Abs(dashedCost-want) > 1e-9 || math.Abs(dottedCost-want) > 1e-9 {
			t.Fatalf("costs = (dashed %.6f, dotted %.6f), want both %.6f", dashedCost, dottedCost, want)
		}
	})

	t.Run("provider override on dashed beats bare override for dotted spelling", func(t *testing.T) {
		t.Parallel()
		db := New(BundledModels, map[string]ModelOverride{
			"claude-sonnet-4-5": {
				Pricing: &PricingOverride{
					InputPerToken:  float64Ptr(9e-6),
					OutputPerToken: float64Ptr(45e-6),
				},
			},
			"anthropic/claude-sonnet-4-5": {
				Pricing: &PricingOverride{
					InputPerToken:  float64Ptr(11e-6),
					OutputPerToken: float64Ptr(55e-6),
				},
			},
		})
		got, ok := db.CalculateProviderCost("claude-sonnet-4.5", "anthropic", "", 100_000, 10_000, CostOptions{})
		if !ok {
			t.Fatal("dotted cost missing")
		}
		const want = 1.65 // 0.1 * 11 + 0.01 * 55
		if math.Abs(got-want) > 1e-9 {
			t.Fatalf("dotted cost = %.6f, want %.6f from provider override", got, want)
		}
	})
}
