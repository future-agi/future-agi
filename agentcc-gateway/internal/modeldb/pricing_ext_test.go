package modeldb

import (
	"math"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func bundledDB() *ModelDB { return New(BundledModels, nil) }

func near(got, want float64) bool { return math.Abs(got-want) <= 1e-12 }

func TestPricesCarryBundledExtPricing(t *testing.T) {
	db := bundledDB()
	cases := []struct {
		model string
		check func(p Prices) bool
		want  string
	}{
		{"claude-sonnet-4-5", func(p Prices) bool { return near(p.Card.CacheWrite, 3.75e-6) && near(p.Card.CacheRead, 3e-7) }, "cache write 3.75e-6, cache read 3e-7"},
		{"dashscope/qwen-turbo", func(p Prices) bool { return near(p.Card.Reasoning, 5e-7) }, "reasoning 5e-7"},
		{"tts-1", func(p Prices) bool { return near(p.PerCharacter, 1.5e-5) }, "per character 1.5e-5"},
		{"whisper-1", func(p Prices) bool { return near(p.PerSecond, 1e-4) }, "per second 1e-4"},
		{"rerank-english-v3.0", func(p Prices) bool { return near(p.PerQuery, 0.002) }, "per query 0.002"},
	}
	for _, c := range cases {
		p, ok := db.Prices("", c.model)
		if !ok || !c.check(p) {
			t.Errorf("%s: prices = %+v (ok %v), want %s", c.model, p, ok, c.want)
		}
		if p.Card.Source != models.PriceSourceModelDB {
			t.Errorf("%s: source = %q, want modeldb", c.model, p.Card.Source)
		}
	}
}

// An entry a catalog or an override replaced keeps no bundled extension: its
// own prices differ from the bundled ones, so the bundled cache-write rate
// is not this entry's.
func TestExtPricingNotAttachedToAReplacedEntry(t *testing.T) {
	replaced := WithExtra(BundledModels, map[string]*ModelInfo{
		"claude-sonnet-4-5": {Mode: ModeChat, Pricing: PricingInfo{InputPerToken: 9e-6, OutputPerToken: 9e-5}},
	})
	p, ok := New(replaced, nil).Prices("", "claude-sonnet-4-5")
	if !ok || p.Card.Prompt != 9e-6 || p.Card.CacheWrite != 0 {
		t.Fatalf("prices = %+v; want the replacement's own prices and no bundled cache-write rate", p)
	}
}

func TestPricesPreferTheProviderQualifiedEntry(t *testing.T) {
	db := New(map[string]*ModelInfo{
		"claude-x":                       {Mode: ModeChat, Pricing: PricingInfo{InputPerToken: 3e-6, OutputPerToken: 15e-6}},
		"openrouter/anthropic/claude-x":  {Mode: ModeChat, Pricing: PricingInfo{InputPerToken: 2e-6, OutputPerToken: 10e-6}},
		"openrouter/vendor/unpriced-one": {Mode: ModeChat},
	}, nil)

	p, ok := db.Prices("openrouter", "anthropic/claude-x")
	if !ok || !p.Qualified || p.Card.Prompt != 2e-6 {
		t.Fatalf("prices = %+v; want the provider's own entry", p)
	}
	p, ok = db.Prices("openai", "claude-x")
	if !ok || p.Qualified || p.Card.Prompt != 3e-6 {
		t.Fatalf("prices = %+v; want the model's own entry, not provider-qualified", p)
	}
	// A provider entry with no price falls back to the model's own.
	if _, ok := db.Prices("openrouter", "vendor/unpriced-one"); ok {
		t.Fatal("an entry with no price at all must not count as priced")
	}
	if _, ok := db.Prices("", "nobody/knows"); ok {
		t.Fatal("an unknown model has no prices")
	}
}

func TestPricesDoNotFallBackToUnsourcedEntries(t *testing.T) {
	db := bundledDB()
	unpriced := []struct {
		provider, model string
	}{
		{"openrouter", "grok-4"},
		{"azure", "grok-4"},
		{"openrouter", "xai/grok-4"},
		{"", "openrouter/grok-4"},
		{"", "azure/grok-4"},
		{"bedrock", "claude-sonnet-4-5"},
		{"vertex_ai", "grok-4"},
	}
	for _, tc := range unpriced {
		if p, ok := db.Prices(tc.provider, tc.model); ok {
			t.Errorf("Prices(%q, %q) = %+v, want unpriced (ok=false)", tc.provider, tc.model, p)
		}
	}
	for _, tc := range []struct {
		provider, model string
		wantQualified   bool
	}{
		{"xai", "grok-4", true},
		{"x-ai", "grok-4", false},
		{"", "grok-4", false},
		{"openai", "whisper-1", false},
	} {
		p, ok := db.Prices(tc.provider, tc.model)
		if !ok || p.Qualified != tc.wantQualified {
			t.Errorf("Prices(%q, %q) = (ok=%v, qualified=%v), want (ok=true, qualified=%v)",
				tc.provider, tc.model, ok, p.Qualified, tc.wantQualified)
		}
	}
}

// The table files a vendor's own prices under sub-provider names
// ("vertex_ai-language-models", "cohere_chat", "bedrock_mantle",
// "azure_text"...), and a Bedrock inference-profile ARN is priced by its last
// segment. These are the provider's own sourced prices and must stay priced,
// from the entry named here.
func TestPricesKeepTheVendorsOwnSubProviderEntries(t *testing.T) {
	// Prices are compared with the stored entries, which hold 2026's prices
	// for the entries the schedule dates.
	pricingClockAt(t, lastSecondOf2026)
	db := bundledDB()
	const haikuProfile = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-haiku-4-5-20251001-v1:0"
	for _, tc := range []struct {
		provider, model, wantID string
		wantQualified           bool
	}{
		{"vertex", "gemini-2.5-flash", "gemini-2.5-flash", false},
		{"vertex_ai", "gemini-2.5-flash", "gemini-2.5-flash", false},
		{"vertex", "gemini-2.5-pro", "gemini-2.5-pro", false},
		{"vertex", "gemini-2.0-flash-001", "gemini-2.0-flash-001", false},
		{"vertex", "text-embedding-005", "text-embedding-005", false},
		{"vertex", "vertex_ai/gemini-2.5-flash", "gemini-2.5-flash", false},
		{"vertex", "vertex_ai/claude-3-5-haiku", "vertex_ai/claude-3-5-haiku", false},
		{"vertex_ai", "vertex_ai/claude-3-5-haiku", "vertex_ai/claude-3-5-haiku", true},
		{"vertex", "vertex_ai/meta/llama-3.3-70b-instruct-maas", "vertex_ai/meta/llama-3.3-70b-instruct-maas", false},
		{"cohere", "command-r", "command-r", false},
		{"cohere", "command-r-plus", "command-r-plus", false},
		{"cohere", "cohere/command-r", "command-r", false},
		{"bedrock", haikuProfile, "us.anthropic.claude-haiku-4-5-20251001-v1:0", false},
		{"bedrock", "bedrock/" + haikuProfile, "us.anthropic.claude-haiku-4-5-20251001-v1:0", false},
		{"bedrock", "bedrock_mantle/anthropic.claude-haiku-4-5", "bedrock_mantle/anthropic.claude-haiku-4-5", false},
		{"azure", "azure/gpt-35-turbo-instruct", "azure/gpt-35-turbo-instruct", true},
		{"fireworks", "fireworks-ai-embedding-up-to-150m", "fireworks-ai-embedding-up-to-150m", false},
		{"vercel", "vercel_ai_gateway/alibaba/qwen-3-14b", "vercel_ai_gateway/alibaba/qwen-3-14b", false},
		{"openai", "gpt-3.5-turbo-instruct", "gpt-3.5-turbo-instruct", false},
		{"openai", "eu/gpt-4.1", "gpt-4.1", false},
		{"groq", "meta-llama/llama-4-scout", "llama-4-scout", false},
		{"gemini", "google/gemini-3.6-flash", "gemini/gemini-3.6-flash", true},
		// An exact "vendor/model" entry wins over the bare model's.
		{"deepseek", "deepseek/deepseek-r1", "deepseek/deepseek-r1", true},
		{"perplexity", "perplexity/perplexity/sonar", "perplexity/perplexity/sonar", true},
	} {
		p, ok := db.Prices(tc.provider, tc.model)
		if !ok || p.ID != tc.wantID || p.Qualified != tc.wantQualified {
			t.Errorf("Prices(%q, %q) = (ok=%v, id=%q, qualified=%v), want (ok=true, id=%q, qualified=%v)",
				tc.provider, tc.model, ok, p.ID, p.Qualified, tc.wantID, tc.wantQualified)
			continue
		}
		if info := db.models[tc.wantID]; info == nil || p.Card.Prompt != info.Pricing.InputPerToken {
			t.Errorf("Prices(%q, %q) prompt = %v, want entry %q's input price", tc.provider, tc.model, p.Card.Prompt, tc.wantID)
		}
	}
	// Another vendor's entry, or the same lookups on another vendor, stay unpriced.
	for _, tc := range []struct{ provider, model string }{
		{"anthropic", "us.anthropic.claude-haiku-4-5-20251001-v1:0"},
		{"anthropic", haikuProfile},
		{"openai", haikuProfile},
		{"bedrock", "amazon-nova/nova-lite-v1"},
		{"anthropic", "vertex_ai/claude-3-5-haiku"},
		{"gemini", "text-embedding-005"},
		{"openrouter", "eu/gpt-4.1"},
		{"azure", "command-r"},
	} {
		if p, ok := db.Prices(tc.provider, tc.model); ok {
			t.Errorf("Prices(%q, %q) = %+v, want unpriced (another vendor's entry)", tc.provider, tc.model, p)
		}
	}
}

func TestImagePriceBySizeAndQuality(t *testing.T) {
	db := bundledDB()
	cases := []struct {
		model, size, quality string
		want                 float64
	}{
		{"dall-e-3", "1024x1024", "standard", 0.04},
		{"dall-e-3", "1024x1024", "", 0.04}, // standard is dall-e-3's default quality
		{"dall-e-3", "1024x1024", "hd", 0.08},
		{"dall-e-3", "1792x1024", "hd", 0.12},
		{"openai/dall-e-3", "1024x1792", "standard", 0.08},
		{"dall-e-2", "512x512", "", 0.018},
		{"gpt-image-1", "1024x1024", "low", 0.011},
		{"dall-e-3", "640x480", "", 0.04}, // no size-specific price: the model's flat price
	}
	for _, c := range cases {
		got, ok := db.ImagePrice(c.model, c.size, c.quality)
		if !ok || math.Abs(got-c.want) > 0.0005 {
			t.Errorf("ImagePrice(%s, %s, %q) = %v, %v; want %v", c.model, c.size, c.quality, got, ok, c.want)
		}
	}
	if _, ok := db.ImagePrice("gpt-4o", "1024x1024", ""); ok {
		t.Error("a chat model has no image price")
	}
}
