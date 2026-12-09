package modeldb

import (
	"sort"
	"strings"
)

// FrontierModelSpec defines a canonical Dec-2026 frontier or open-weight model
// served by the Future AGI AI Gateway, including verified token pricing,
// context limits, capability flags, aliases, and multi-provider fallback order.
type FrontierModelSpec struct {
	ID                string
	Provider          string
	Aliases           []string
	FallbackProviders []string
	MaxInputTokens    int
	MaxOutputTokens   int
	InputPerMTok      float64
	OutputPerMTok     float64
	CachedInputPerM   float64
	Capabilities      CapabilityFlags
}

var frontierModelSpecs = []FrontierModelSpec{
	// OpenAI
	{
		ID: "gpt-5", Provider: "openai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    400000, MaxOutputTokens: 128000,
		InputPerMTok: 1.25, OutputPerMTok: 10.00, CachedInputPerM: 0.125,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gpt-5-mini", Provider: "openai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    400000, MaxOutputTokens: 128000,
		InputPerMTok: 0.25, OutputPerMTok: 2.00, CachedInputPerM: 0.025,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gpt-5-nano", Provider: "openai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    400000, MaxOutputTokens: 128000,
		InputPerMTok: 0.05, OutputPerMTok: 0.40, CachedInputPerM: 0.005,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gpt-4.1", Provider: "openai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    1047576, MaxOutputTokens: 32768,
		InputPerMTok: 2.00, OutputPerMTok: 8.00, CachedInputPerM: 0.50,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true,
		},
	},
	{
		ID: "gpt-4.1-mini", Provider: "openai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    1047576, MaxOutputTokens: 32768,
		InputPerMTok: 0.40, OutputPerMTok: 1.60, CachedInputPerM: 0.10,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true,
		},
	},
	{
		ID: "gpt-4.1-nano", Provider: "openai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    1047576, MaxOutputTokens: 32768,
		InputPerMTok: 0.10, OutputPerMTok: 0.40, CachedInputPerM: 0.025,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true,
		},
	},
	{
		ID: "gpt-4o", Provider: "openai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    128000, MaxOutputTokens: 16384,
		InputPerMTok: 2.50, OutputPerMTok: 10.00, CachedInputPerM: 1.25,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true,
		},
	},
	{
		ID: "gpt-4o-mini", Provider: "openai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    128000, MaxOutputTokens: 16384,
		InputPerMTok: 0.15, OutputPerMTok: 0.60, CachedInputPerM: 0.075,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true,
		},
	},
	{
		ID: "o3", Provider: "openai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    200000, MaxOutputTokens: 100000,
		InputPerMTok: 2.00, OutputPerMTok: 8.00, CachedInputPerM: 0.50,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "o3-mini", Provider: "openai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    200000, MaxOutputTokens: 100000,
		InputPerMTok: 1.10, OutputPerMTok: 4.40, CachedInputPerM: 0.55,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "o4-mini", Provider: "openai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    200000, MaxOutputTokens: 100000,
		InputPerMTok: 1.10, OutputPerMTok: 4.40, CachedInputPerM: 0.275,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},

	// Anthropic
	{
		ID: "claude-opus-4-5", Provider: "anthropic",
		FallbackProviders: []string{"bedrock", "vertex", "openrouter"},
		MaxInputTokens:    200000, MaxOutputTokens: 64000,
		InputPerMTok: 5.00, OutputPerMTok: 25.00, CachedInputPerM: 0.50,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "claude-sonnet-4-5", Provider: "anthropic",
		FallbackProviders: []string{"bedrock", "vertex", "openrouter"},
		MaxInputTokens:    200000, MaxOutputTokens: 64000,
		InputPerMTok: 3.00, OutputPerMTok: 15.00, CachedInputPerM: 0.30,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "claude-haiku-4-5", Provider: "anthropic",
		FallbackProviders: []string{"bedrock", "vertex", "openrouter"},
		MaxInputTokens:    200000, MaxOutputTokens: 64000,
		InputPerMTok: 1.00, OutputPerMTok: 5.00, CachedInputPerM: 0.10,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "claude-3-7-sonnet", Provider: "anthropic",
		Aliases:           []string{"claude-3-7-sonnet-latest", "claude-3-7-sonnet-20250219"},
		FallbackProviders: []string{"bedrock", "vertex", "openrouter"},
		MaxInputTokens:    200000, MaxOutputTokens: 64000,
		InputPerMTok: 3.00, OutputPerMTok: 15.00, CachedInputPerM: 0.30,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "claude-3-5-sonnet", Provider: "anthropic",
		Aliases:           []string{"claude-3-5-sonnet-latest", "claude-3-5-sonnet-20241022"},
		FallbackProviders: []string{"bedrock", "vertex", "openrouter"},
		MaxInputTokens:    200000, MaxOutputTokens: 8192,
		InputPerMTok: 3.00, OutputPerMTok: 15.00, CachedInputPerM: 0.30,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true,
		},
	},
	{
		ID: "claude-3-5-haiku", Provider: "anthropic",
		Aliases:           []string{"claude-3-5-haiku-latest", "claude-3-5-haiku-20241022"},
		FallbackProviders: []string{"bedrock", "vertex", "openrouter"},
		MaxInputTokens:    200000, MaxOutputTokens: 8192,
		InputPerMTok: 0.80, OutputPerMTok: 4.00, CachedInputPerM: 0.08,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true,
		},
	},

	// Google
	{
		ID: "gemini-3-pro", Provider: "google",
		FallbackProviders: []string{"vertex", "openrouter"},
		MaxInputTokens:    1048576, MaxOutputTokens: 65536,
		InputPerMTok: 2.00, OutputPerMTok: 12.00, CachedInputPerM: 0.20,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, AudioInput: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gemini-3-flash", Provider: "google",
		FallbackProviders: []string{"vertex", "openrouter"},
		MaxInputTokens:    1048576, MaxOutputTokens: 65536,
		InputPerMTok: 0.50, OutputPerMTok: 3.00, CachedInputPerM: 0.05,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, AudioInput: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gemini-2.5-pro", Provider: "google",
		FallbackProviders: []string{"vertex", "openrouter"},
		MaxInputTokens:    1048576, MaxOutputTokens: 65536,
		InputPerMTok: 1.25, OutputPerMTok: 10.00, CachedInputPerM: 0.3125,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, AudioInput: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gemini-2.5-flash", Provider: "google",
		FallbackProviders: []string{"vertex", "openrouter"},
		MaxInputTokens:    1048576, MaxOutputTokens: 65536,
		InputPerMTok: 0.30, OutputPerMTok: 2.50, CachedInputPerM: 0.03,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, AudioInput: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gemini-2.5-flash-lite", Provider: "google",
		FallbackProviders: []string{"vertex", "openrouter"},
		MaxInputTokens:    1048576, MaxOutputTokens: 65536,
		InputPerMTok: 0.10, OutputPerMTok: 0.40, CachedInputPerM: 0.01,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, AudioInput: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},

	// DeepSeek
	{
		ID: "deepseek-v4.1-flash-1017", Provider: "deepseek",
		Aliases:           []string{"deepseek-v4.1-flash"},
		FallbackProviders: []string{"together", "fireworks", "openrouter"},
		MaxInputTokens:    131072, MaxOutputTokens: 65536,
		InputPerMTok: 0.14, OutputPerMTok: 0.56, CachedInputPerM: 0.014,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "deepseek-v3", Provider: "deepseek",
		FallbackProviders: []string{"together", "fireworks", "bedrock", "azure", "openrouter"},
		MaxInputTokens:    131072, MaxOutputTokens: 8192,
		InputPerMTok: 0.27, OutputPerMTok: 1.10, CachedInputPerM: 0.07,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true,
		},
	},
	{
		ID: "deepseek-chat", Provider: "deepseek",
		FallbackProviders: []string{"together", "fireworks", "openrouter"},
		MaxInputTokens:    131072, MaxOutputTokens: 8192,
		InputPerMTok: 0.27, OutputPerMTok: 1.10, CachedInputPerM: 0.07,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true,
		},
	},
	{
		ID: "deepseek-reasoner", Provider: "deepseek",
		Aliases:           []string{"deepseek-r1", "r1"},
		FallbackProviders: []string{"together", "fireworks", "bedrock", "azure", "openrouter"},
		MaxInputTokens:    131072, MaxOutputTokens: 65536,
		InputPerMTok: 0.55, OutputPerMTok: 2.19, CachedInputPerM: 0.14,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},

	// xAI
	{
		ID: "grok-4", Provider: "xai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    256000, MaxOutputTokens: 65536,
		InputPerMTok: 3.00, OutputPerMTok: 15.00, CachedInputPerM: 0.75,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "grok-3", Provider: "xai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    131072, MaxOutputTokens: 32768,
		InputPerMTok: 3.00, OutputPerMTok: 15.00, CachedInputPerM: 0.75,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true,
		},
	},
	{
		ID: "grok-3-mini", Provider: "xai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    131072, MaxOutputTokens: 32768,
		InputPerMTok: 0.30, OutputPerMTok: 0.50, CachedInputPerM: 0.075,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},

	// Meta / Open Weights & Specialized Providers (Groq, Together, Fireworks, Bedrock, Vertex, Azure OpenAI)
	{
		ID: "llama-4-maverick", Provider: "groq",
		Aliases:           []string{"meta-llama/llama-4-maverick-17b-128e-instruct"},
		FallbackProviders: []string{"together", "fireworks", "bedrock", "vertex", "azure", "openrouter"},
		MaxInputTokens:    1048576, MaxOutputTokens: 32768,
		InputPerMTok: 0.20, OutputPerMTok: 0.60,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true,
		},
	},
	{
		ID: "llama-4-scout", Provider: "groq",
		Aliases:           []string{"meta-llama/llama-4-scout-17b-16e-instruct"},
		FallbackProviders: []string{"together", "fireworks", "bedrock", "vertex", "azure", "openrouter"},
		MaxInputTokens:    10485760, MaxOutputTokens: 32768,
		InputPerMTok: 0.11, OutputPerMTok: 0.34,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true,
		},
	},
	{
		ID: "llama-3.3-70b", Provider: "groq",
		Aliases:           []string{"llama-3.3-70b-versatile", "meta-llama/llama-3.3-70b-instruct"},
		FallbackProviders: []string{"together", "fireworks", "bedrock", "vertex", "azure", "openrouter"},
		MaxInputTokens:    131072, MaxOutputTokens: 32768,
		InputPerMTok: 0.59, OutputPerMTok: 0.79,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true,
		},
	},
	{
		ID: "mistral-large", Provider: "mistral",
		Aliases:           []string{"mistral-large-latest"},
		FallbackProviders: []string{"bedrock", "vertex", "azure", "openrouter"},
		MaxInputTokens:    131072, MaxOutputTokens: 32768,
		InputPerMTok: 2.00, OutputPerMTok: 6.00,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true,
		},
	},
	{
		ID: "codestral", Provider: "mistral",
		Aliases:           []string{"codestral-latest"},
		FallbackProviders: []string{"vertex", "azure", "openrouter"},
		MaxInputTokens:    256000, MaxOutputTokens: 32768,
		InputPerMTok: 0.30, OutputPerMTok: 0.90,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true,
		},
	},
	{
		ID: "qwen3-235b", Provider: "together",
		Aliases:           []string{"qwen3-235b-a22b", "qwen/qwen3-235b-a22b"},
		FallbackProviders: []string{"fireworks", "groq", "bedrock", "vertex", "openrouter"},
		MaxInputTokens:    131072, MaxOutputTokens: 32768,
		InputPerMTok: 0.20, OutputPerMTok: 0.60,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, Reasoning: true,
		},
	},
	{
		ID: "qwen3-coder", Provider: "together",
		Aliases:           []string{"qwen3-coder-480b-a35b", "qwen/qwen3-coder"},
		FallbackProviders: []string{"fireworks", "bedrock", "vertex", "openrouter"},
		MaxInputTokens:    262144, MaxOutputTokens: 65536,
		InputPerMTok: 0.22, OutputPerMTok: 0.95,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, Reasoning: true,
		},
	},
	{
		ID: "command-a", Provider: "cohere",
		Aliases:           []string{"command-a-03-2025"},
		FallbackProviders: []string{"azure", "bedrock", "openrouter"},
		MaxInputTokens:    256000, MaxOutputTokens: 8192,
		InputPerMTok: 2.50, OutputPerMTok: 10.00,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true,
		},
	},
	{
		ID: "sonar-pro", Provider: "perplexity",
		FallbackProviders: []string{"openrouter"},
		MaxInputTokens:    200000, MaxOutputTokens: 8192,
		InputPerMTok: 3.00, OutputPerMTok: 15.00,
		Capabilities: CapabilityFlags{
			Vision: true, Streaming: true, ResponseSchema: true, SystemMessages: true,
		},
	},
	{
		ID: "sonar-reasoning-pro", Provider: "perplexity",
		FallbackProviders: []string{"openrouter"},
		MaxInputTokens:    128000, MaxOutputTokens: 8192,
		InputPerMTok: 2.00, OutputPerMTok: 8.00,
		Capabilities: CapabilityFlags{
			Streaming: true, ResponseSchema: true, SystemMessages: true, Reasoning: true,
		},
	},
}

func (s FrontierModelSpec) toModelInfo(id, provider string) *ModelInfo {
	fallbacks := make([]string, len(s.FallbackProviders))
	copy(fallbacks, s.FallbackProviders)
	return &ModelInfo{
		ID:                id,
		Provider:          provider,
		Mode:              ModeChat,
		MaxInputTokens:    s.MaxInputTokens,
		MaxOutputTokens:   s.MaxOutputTokens,
		FallbackProviders: fallbacks,
		Pricing: PricingInfo{
			InputPerToken:       s.InputPerMTok / 1_000_000,
			OutputPerToken:      s.OutputPerMTok / 1_000_000,
			CachedInputPerToken: s.CachedInputPerM / 1_000_000,
		},
		Capabilities: s.Capabilities,
	}
}

// addFrontierModels ensures every canonical Dec-2026 frontier and open-weight
// model (plus its provider-qualified and fallback-provider aliases) is
// registered in bundled with verified pricing, context windows, capabilities,
// and fallback routing order. Existing bundled pricing/limits are preserved
// when already present so upstream table pins stay intact.
func addFrontierModels(bundled map[string]*ModelInfo) {
	for _, spec := range frontierModelSpecs {
		upsertFrontierModel(bundled, spec.ID, spec.Provider, spec)
		upsertFrontierModel(bundled, spec.Provider+"/"+spec.ID, spec.Provider, spec)
		for _, alias := range spec.Aliases {
			if alias == "" {
				continue
			}
			upsertFrontierModel(bundled, alias, spec.Provider, spec)
			if !strings.Contains(alias, "/") {
				upsertFrontierModel(bundled, spec.Provider+"/"+alias, spec.Provider, spec)
			}
		}
		for _, fb := range spec.FallbackProviders {
			if fb == "" || fb == spec.Provider {
				continue
			}
			key := fb + "/" + spec.ID
			if _, exists := bundled[key]; !exists {
				bundled[key] = spec.toModelInfo(key, fb)
			}
		}
	}
}

func upsertFrontierModel(bundled map[string]*ModelInfo, key, provider string, spec FrontierModelSpec) {
	existing, ok := bundled[key]
	if !ok {
		bundled[key] = spec.toModelInfo(key, provider)
		return
	}
	if existing.Mode == "" {
		existing.Mode = ModeChat
	}
	if existing.Provider == "" {
		existing.Provider = provider
	}
	if existing.MaxInputTokens <= 0 {
		existing.MaxInputTokens = spec.MaxInputTokens
	}
	if existing.MaxOutputTokens <= 0 {
		existing.MaxOutputTokens = spec.MaxOutputTokens
	}
	if !existing.Pricing.HasPricing() {
		existing.Pricing.InputPerToken = spec.InputPerMTok / 1_000_000
		existing.Pricing.OutputPerToken = spec.OutputPerMTok / 1_000_000
	}
	if existing.Pricing.CachedInputPerToken == 0 && spec.CachedInputPerM > 0 {
		existing.Pricing.CachedInputPerToken = spec.CachedInputPerM / 1_000_000
	}
	if len(existing.FallbackProviders) == 0 && len(spec.FallbackProviders) > 0 {
		existing.FallbackProviders = append([]string(nil), spec.FallbackProviders...)
	}
	// Backfill unstated capability flags without clearing stated flags.
	if spec.Capabilities.FunctionCalling && !existing.Capabilities.FunctionCalling {
		existing.Capabilities.FunctionCalling = true
		existing.Capabilities.FunctionCallingUnstated = false
	}
	if spec.Capabilities.Vision && !existing.Capabilities.Vision {
		existing.Capabilities.Vision = true
		existing.Capabilities.VisionUnstated = false
	}
	if spec.Capabilities.Reasoning && !existing.Capabilities.Reasoning {
		existing.Capabilities.Reasoning = true
	}
	if spec.Capabilities.Streaming && !existing.Capabilities.Streaming {
		existing.Capabilities.Streaming = true
	}
	if spec.Capabilities.ResponseSchema && !existing.Capabilities.ResponseSchema {
		existing.Capabilities.ResponseSchema = true
		existing.Capabilities.ResponseSchemaUnstated = false
	}
	if spec.Capabilities.PromptCaching && !existing.Capabilities.PromptCaching {
		existing.Capabilities.PromptCaching = true
	}
}

// FrontierCatalog returns a sorted copy of the canonical frontier and
// open-weight model catalog.
func FrontierCatalog() []*ModelInfo {
	out := make([]*ModelInfo, 0, len(frontierModelSpecs))
	for _, spec := range frontierModelSpecs {
		out = append(out, spec.toModelInfo(spec.ID, spec.Provider))
	}
	sort.Slice(out, func(i, j int) bool { return out[i].ID < out[j].ID })
	return out
}

// ResolveFallbackChain returns the ordered provider chain (primary followed by
// configured fallbacks, deduplicated) for a model ID.
func (db *ModelDB) ResolveFallbackChain(modelID string) []string {
	info, ok := db.Get(modelID)
	if !ok || info == nil {
		return nil
	}
	chain := make([]string, 0, 1+len(info.FallbackProviders))
	seen := make(map[string]bool, 1+len(info.FallbackProviders))
	if info.Provider != "" {
		chain = append(chain, info.Provider)
		seen[info.Provider] = true
	}
	for _, fb := range info.FallbackProviders {
		if fb == "" || seen[fb] {
			continue
		}
		seen[fb] = true
		chain = append(chain, fb)
	}
	return chain
}
