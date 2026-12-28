package modeldb

import (
	"sort"
	"strings"
)

// FrontierModelSpec defines a canonical frontier or open-weight model catalog
// entry with snapshot reference pricing (audited 2026-12-10 against vendor
// price cards and OpenRouter first-party endpoints), context limits, capability
// flags, aliases, optional deprecation date, and multi-provider fallback order.
// Entries from the maintained litellm.json / runtime-refreshed pricing table
// take precedence whenever already present.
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
	// PriceRow is the price list row with this model's price on a connection to
	// Provider's own API (geminiRow), where the name "<Provider>/<ID>" is also
	// what other services call the model.
	PriceRow        string
	DeprecationDate string
	SourceURL       string
	Capabilities    CapabilityFlags
}

var frontierModelSpecs = []FrontierModelSpec{
	// OpenAI (Dec-2026 flagships)
	{
		ID: "gpt-6.2-sol", Provider: "openai",
		Aliases:           []string{"gpt-6.2-sol-pro"},
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    1048576, MaxOutputTokens: 128000,
		InputPerMTok: 2.00, OutputPerMTok: 10.00, CachedInputPerM: 0.10,
		SourceURL: "https://openai.com/api/pricing/",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gpt-6.2-astra", Provider: "openai",
		Aliases:           []string{"gpt-6.2-astra-pro"},
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    1048576, MaxOutputTokens: 128000,
		InputPerMTok: 8.00, OutputPerMTok: 40.00, CachedInputPerM: 0.40,
		SourceURL: "https://openai.com/api/pricing/",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gpt-6.1-sol", Provider: "openai",
		Aliases:           []string{"gpt-6.1-sol-pro"},
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    922000, MaxOutputTokens: 128000,
		InputPerMTok: 2.00, OutputPerMTok: 10.00, CachedInputPerM: 0.20,
		SourceURL: "https://openai.com/api/pricing/",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gpt-6-sol", Provider: "openai",
		Aliases:           []string{"gpt-6-sol-pro"},
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    922000, MaxOutputTokens: 128000,
		InputPerMTok: 2.00, OutputPerMTok: 10.00, CachedInputPerM: 0.20,
		SourceURL: "https://openai.com/api/pricing/",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gpt-6.1-terra", Provider: "openai",
		Aliases:           []string{"gpt-6.1-terra-pro"},
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    922000, MaxOutputTokens: 128000,
		InputPerMTok: 1.00, OutputPerMTok: 5.00, CachedInputPerM: 0.05,
		SourceURL: "https://openai.com/api/pricing/",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gpt-6-luna", Provider: "openai",
		Aliases:           []string{"gpt-6-luna-pro"},
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    922000, MaxOutputTokens: 128000,
		InputPerMTok: 0.10, OutputPerMTok: 0.50, CachedInputPerM: 0.01,
		SourceURL: "https://openai.com/api/pricing/",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gpt-5.4", Provider: "openai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    1050000, MaxOutputTokens: 128000,
		InputPerMTok: 2.50, OutputPerMTok: 15.00, CachedInputPerM: 0.25,
		SourceURL: "https://openai.com/api/pricing/",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gpt-5.4-mini", Provider: "openai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    272000, MaxOutputTokens: 128000,
		InputPerMTok: 0.75, OutputPerMTok: 4.50, CachedInputPerM: 0.075,
		SourceURL: "https://openai.com/api/pricing/",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	// OpenAI (legacy / retiring)
	{
		ID: "gpt-5", Provider: "openai", // calendar:allow deprecated frontier metadata entry
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    272000, MaxOutputTokens: 128000,
		InputPerMTok: 1.25, OutputPerMTok: 10.00, CachedInputPerM: 0.125,
		DeprecationDate: "2026-12-11",
		SourceURL:       "https://platform.openai.com/docs/deprecations",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gpt-5-mini", Provider: "openai", // calendar:allow deprecated frontier metadata entry
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    272000, MaxOutputTokens: 128000,
		InputPerMTok: 0.25, OutputPerMTok: 2.00, CachedInputPerM: 0.025,
		DeprecationDate: "2026-12-11",
		SourceURL:       "https://platform.openai.com/docs/deprecations",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gpt-5-nano", Provider: "openai", // calendar:allow deprecated frontier metadata entry
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    272000, MaxOutputTokens: 128000,
		InputPerMTok: 0.05, OutputPerMTok: 0.40, CachedInputPerM: 0.005,
		DeprecationDate: "2026-12-11",
		SourceURL:       "https://platform.openai.com/docs/deprecations",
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
		ID: "o3", Provider: "openai", // calendar:allow deprecated frontier metadata entry
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    200000, MaxOutputTokens: 100000,
		InputPerMTok: 2.00, OutputPerMTok: 8.00, CachedInputPerM: 0.50,
		DeprecationDate: "2026-12-11",
		SourceURL:       "https://platform.openai.com/docs/deprecations",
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
		DeprecationDate: "2026-10-23",
		SourceURL:       "https://platform.openai.com/docs/deprecations",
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

	// Anthropic (Dec-2026 flagships)
	{
		ID: "claude-opus-5-5", Provider: "anthropic",
		Aliases:           []string{"claude-opus-5.5"},
		FallbackProviders: []string{"bedrock", "vertex", "openrouter"},
		MaxInputTokens:    1000000, MaxOutputTokens: 128000,
		InputPerMTok: 4.00, OutputPerMTok: 20.00, CachedInputPerM: 0.20,
		SourceURL: "https://platform.claude.com/docs/en/about-claude/pricing#model-pricing",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "claude-sonnet-5-5", Provider: "anthropic",
		Aliases:           []string{"claude-sonnet-5.5"},
		FallbackProviders: []string{"bedrock", "vertex", "openrouter"},
		MaxInputTokens:    1000000, MaxOutputTokens: 128000,
		InputPerMTok: 2.00, OutputPerMTok: 10.00, CachedInputPerM: 0.10,
		SourceURL: "https://platform.claude.com/docs/en/about-claude/pricing#model-pricing",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "claude-haiku-5-5", Provider: "anthropic",
		Aliases:           []string{"claude-haiku-5.5"},
		FallbackProviders: []string{"bedrock", "vertex", "openrouter"},
		MaxInputTokens:    1000000, MaxOutputTokens: 128000,
		InputPerMTok: 0.10, OutputPerMTok: 0.50, CachedInputPerM: 0.01,
		SourceURL: "https://platform.claude.com/docs/en/about-claude/pricing#model-pricing",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "claude-fable-5-2", Provider: "anthropic",
		Aliases:           []string{"claude-fable-5.2"},
		FallbackProviders: []string{"bedrock", "vertex", "openrouter"},
		MaxInputTokens:    1000000, MaxOutputTokens: 128000,
		InputPerMTok: 8.00, OutputPerMTok: 40.00, CachedInputPerM: 0.20,
		SourceURL: "https://platform.claude.com/docs/en/about-claude/pricing#model-pricing",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "claude-mythos-5-2", Provider: "anthropic",
		Aliases:           []string{"claude-mythos-5.2"},
		FallbackProviders: []string{"bedrock", "vertex", "openrouter"},
		MaxInputTokens:    1000000, MaxOutputTokens: 128000,
		InputPerMTok: 8.00, OutputPerMTok: 40.00, CachedInputPerM: 0.20,
		SourceURL: "https://platform.claude.com/docs/en/about-claude/pricing#model-pricing",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	// Anthropic (previous generation)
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
		DeprecationDate: "2026-02-19",
		SourceURL:       "https://docs.anthropic.com/en/docs/about-claude/model-deprecations",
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
		DeprecationDate: "2025-10-01",
		SourceURL:       "https://docs.anthropic.com/en/docs/about-claude/model-deprecations",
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
		DeprecationDate: "2025-10-01",
		SourceURL:       "https://docs.anthropic.com/en/docs/about-claude/model-deprecations",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true,
		},
	},

	// Google (Dec-2026 flagships)
	{
		ID: "gemini-4-carbon", Provider: "google",
		FallbackProviders: []string{"vertex", "openrouter"},
		MaxInputTokens:    1048576, MaxOutputTokens: 943718,
		InputPerMTok: 1.25, OutputPerMTok: 10.00, CachedInputPerM: 0.20,
		SourceURL: "https://ai.google.dev/gemini-api/docs/pricing",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, AudioInput: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gemini-4-argon", Provider: "google",
		FallbackProviders: []string{"vertex", "openrouter"},
		MaxInputTokens:    1048576, MaxOutputTokens: 1048576,
		InputPerMTok: 4.00, OutputPerMTok: 20.00, CachedInputPerM: 0.20,
		SourceURL: "https://ai.google.dev/gemini-api/docs/pricing",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, AudioInput: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gemini-4-neon", Provider: "google",
		FallbackProviders: []string{"vertex", "openrouter"},
		MaxInputTokens:    1048576, MaxOutputTokens: 943718,
		InputPerMTok: 3.00, OutputPerMTok: 15.00, CachedInputPerM: 0.15,
		SourceURL: "https://ai.google.dev/gemini-api/docs/pricing",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, AudioInput: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "gemini-4-hydrogen", Provider: "google",
		FallbackProviders: []string{"vertex", "openrouter"},
		MaxInputTokens:    1048576, MaxOutputTokens: 943718,
		InputPerMTok: 0.50, OutputPerMTok: 3.00, CachedInputPerM: 0.075,
		SourceURL: "https://ai.google.dev/gemini-api/docs/pricing",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, AudioInput: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	// Google (previous generation)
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
		PriceRow:        "gemini/gemini-2.5-pro",
		DeprecationDate: "2026-10-20",
		SourceURL:       "https://ai.google.dev/gemini-api/docs/deprecations",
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
		DeprecationDate: "2026-10-20",
		SourceURL:       "https://ai.google.dev/gemini-api/docs/deprecations",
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
		DeprecationDate: "2026-10-20",
		SourceURL:       "https://ai.google.dev/gemini-api/docs/deprecations",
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
		MaxInputTokens:    1048576, MaxOutputTokens: 65536,
		InputPerMTok: 0.30, OutputPerMTok: 1.20, CachedInputPerM: 0.03,
		SourceURL: "https://api-docs.deepseek.com/quick_start/pricing",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "deepseek-v3", Provider: "deepseek",
		FallbackProviders: []string{"together", "fireworks", "bedrock", "azure", "openrouter"},
		MaxInputTokens:    65536, MaxOutputTokens: 8192,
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
		InputPerMTok: 0.28, OutputPerMTok: 0.42, CachedInputPerM: 0.028,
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
		InputPerMTok: 0.28, OutputPerMTok: 0.42, CachedInputPerM: 0.028,
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},

	// xAI
	{
		ID: "grok-4.7", Provider: "xai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    500000, MaxOutputTokens: 131072,
		InputPerMTok: 2.00, OutputPerMTok: 6.00, CachedInputPerM: 0.50,
		SourceURL: "https://docs.x.ai/docs/models",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "grok-4", Provider: "xai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    256000, MaxOutputTokens: 65536,
		InputPerMTok: 1.25, OutputPerMTok: 2.50, CachedInputPerM: 0.20,
		DeprecationDate: "2026-05-15",
		SourceURL:       "https://docs.x.ai/docs/models",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "grok-3", Provider: "xai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    131072, MaxOutputTokens: 32768,
		InputPerMTok: 1.25, OutputPerMTok: 2.50, CachedInputPerM: 0.20,
		DeprecationDate: "2026-05-15",
		SourceURL:       "https://docs.x.ai/docs/models",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true,
		},
	},
	{
		ID: "grok-3-mini", Provider: "xai",
		FallbackProviders: []string{"azure", "openrouter"},
		MaxInputTokens:    131072, MaxOutputTokens: 32768,
		InputPerMTok: 1.25, OutputPerMTok: 2.50, CachedInputPerM: 0.20,
		DeprecationDate: "2026-02-28",
		SourceURL:       "https://docs.x.ai/docs/models",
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
		ID: "mistral-large-4-0", Provider: "mistral",
		FallbackProviders: []string{"bedrock", "vertex", "azure", "openrouter"},
		MaxInputTokens:    1048576, MaxOutputTokens: 131072,
		InputPerMTok: 0.70, OutputPerMTok: 2.10, CachedInputPerM: 0.07,
		SourceURL: "https://mistral.ai/pricing",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "mistral-large", Provider: "mistral",
		Aliases:           []string{"mistral-large-latest"},
		FallbackProviders: []string{"bedrock", "vertex", "azure", "openrouter"},
		MaxInputTokens:    131072, MaxOutputTokens: 32768,
		InputPerMTok: 0.70, OutputPerMTok: 2.10, CachedInputPerM: 0.07,
		SourceURL: "https://docs.mistral.ai/models/mistral-large-4-0.md", // lists both names, read 2026-12-23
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
		ID: "qwen4-max", Provider: "dashscope",
		Aliases:           []string{"qwen/qwen4-max"},
		FallbackProviders: []string{"openrouter"},
		MaxInputTokens:    1000000, MaxOutputTokens: 131072,
		InputPerMTok: 1.425, OutputPerMTok: 4.275, CachedInputPerM: 0.07125,
		SourceURL: "https://www.alibabacloud.com/help/en/model-studio/models",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "qwen4-35b-a3b", Provider: "dashscope",
		Aliases:           []string{"qwen/qwen4-35b-a3b"},
		FallbackProviders: []string{"openrouter"},
		MaxInputTokens:    1000000, MaxOutputTokens: 65536,
		InputPerMTok: 0.06, OutputPerMTok: 0.36, CachedInputPerM: 0.003,
		SourceURL: "https://www.alibabacloud.com/help/en/model-studio/models",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "glm-5.4", Provider: "zai",
		Aliases:           []string{"z-ai/glm-5.4"},
		FallbackProviders: []string{"openrouter"},
		MaxInputTokens:    1048576, MaxOutputTokens: 131072,
		InputPerMTok: 1.40, OutputPerMTok: 4.40, CachedInputPerM: 0.26,
		SourceURL: "https://openrouter.ai/z-ai/glm-5.4",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "minimax-m4", Provider: "minimax",
		Aliases:           []string{"minimax/minimax-m4"},
		FallbackProviders: []string{"openrouter"},
		MaxInputTokens:    1000000, MaxOutputTokens: 131072,
		InputPerMTok: 0.80, OutputPerMTok: 3.10, CachedInputPerM: 0.05,
		SourceURL: "https://www.minimax.io/platform",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, PromptCaching: true, Reasoning: true,
		},
	},
	{
		ID: "muse-ember", Provider: "meta",
		Aliases:           []string{"meta/muse-ember"},
		FallbackProviders: []string{"openrouter"},
		MaxInputTokens:    1048576, MaxOutputTokens: 131072,
		InputPerMTok: 0.10, OutputPerMTok: 0.50,
		SourceURL: "https://openrouter.ai/meta/muse-ember",
		Capabilities: CapabilityFlags{
			FunctionCalling: true, ParallelToolCalls: true, Vision: true, AudioInput: true, PDFInput: true,
			Streaming: true, ResponseSchema: true, SystemMessages: true, Reasoning: true,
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
		DeprecationDate:   s.DeprecationDate,
		FallbackProviders: fallbacks,
		Pricing: PricingInfo{
			InputPerToken:       s.InputPerMTok / 1_000_000,
			OutputPerToken:      s.OutputPerMTok / 1_000_000,
			CachedInputPerToken: s.CachedInputPerM / 1_000_000,
		},
		Capabilities: s.Capabilities,
	}
}

// addFrontierModels registers reference fallback entries for canonical frontier
// and open-weight models (plus their provider-qualified aliases) when absent
// from the maintained pricing table. Existing pricing and context limits from
// litellm.json or runtime-refreshed pricing data are never overwritten.
//
// It adds no "<fallback provider>/<model>" entries: a spec's price is its own
// vendor's, and a fallback provider such as OpenRouter or Azure does not charge
// it (OME-1486). Fallback routing reads FallbackProviders through
// ResolveFallbackChain.
func addFrontierModels(bundled map[string]*ModelInfo) {
	for _, spec := range frontierModelSpecs {
		upsertFrontierModel(bundled, spec.ID, spec.Provider, spec)
		listUnderVendor(bundled, spec.ID, spec.Provider)
		upsertFrontierModel(bundled, spec.Provider+"/"+spec.ID, spec.Provider, spec)
		for _, alias := range spec.Aliases {
			if alias == "" {
				continue
			}
			upsertFrontierModel(bundled, alias, spec.Provider, spec)
			if !strings.Contains(alias, "/") {
				listUnderVendor(bundled, alias, spec.Provider)
				upsertFrontierModel(bundled, spec.Provider+"/"+alias, spec.Provider, spec)
			}
		}
	}
}

// listUnderVendor adds "<vendor>/<id>" as a copy of the vendor's own "<id>"
// entry when the table lists only the latter. A direct call is priced from the
// prefixed entry (PriceKey), and a spec states base rates only: an entry built
// from it has no cache-write, long-prompt or batch price.
func listUnderVendor(bundled map[string]*ModelInfo, id, vendor string) {
	key := vendor + "/" + id
	listed, ok := bundled[id]
	if _, exists := bundled[key]; exists || !ok || listed.Provider != vendor {
		return
	}
	own := *listed
	own.ID, own.copyOf = key, id
	bundled[key] = &own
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
	if existing.DeprecationDate == "" && spec.DeprecationDate != "" {
		existing.DeprecationDate = spec.DeprecationDate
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

// priceRows is each spec's PriceRow under its "<Provider>/<ID>".
var priceRows = func() map[string]string {
	rows := map[string]string{}
	for _, spec := range frontierModelSpecs {
		if spec.PriceRow != "" {
			rows[spec.Provider+"/"+spec.ID] = spec.PriceRow
		}
	}
	return rows
}()

// connectionRow is the row with model's price on the connection, where a lookup
// by name can answer with another: the Gemini API's row (geminiRow), or Vertex
// AI's own (vertexRow). table is "" for a lookup that is given none.
func (db *ModelDB) connectionRow(model, providerID, table string) (string, bool) {
	if row, ok := db.geminiRow(model, providerID, table); ok {
		return row, true
	}
	return db.vertexRow(model, providerID)
}

// vertexRow is Vertex AI's row for a model with a Gemini API price, on a Vertex
// AI connection whose id leads to the Gemini API's row: one with the id
// "gemini".
func (db *ModelDB) vertexRow(model, providerID string) (string, bool) {
	if db.tableVendor != "vertex_ai" {
		return "", false
	}
	gemini := priceRows["google/"+model]
	if gemini == "" || gemini != providerID+"/"+model || db.priceOverridden[gemini] {
		return "", false
	}
	info := db.models[model]
	return model, info != nil && info.Pricing.HasPricing()
}

// ConnectionPriced is info, the entry found for model on providerID, with the
// price a call there is charged where another row has it (connectionRow). The
// rest of the entry, its limits and capabilities, stays.
func (db *ModelDB) ConnectionPriced(info *ModelInfo, providerID, model string) *ModelInfo {
	if db == nil || info == nil {
		return info
	}
	row, ok := db.connectionRow(model, providerID, "")
	if !ok {
		return info
	}
	priced := *info
	priced.Pricing = db.datedInfo(db.models[row], Now()).Pricing
	return &priced
}

// geminiRow is the row with model's price on a connection known to reach
// Google's Gemini API: by the price table it states (or that of the view,
// OnTable), or by its id where neither does. Vertex AI and resellers use the
// name "google/<model>" too, so the entry under it keeps its price for every
// other connection. A price that the operator set under a name the connection
// is looked up by stands.
func (db *ModelDB) geminiRow(model, providerID, table string) (string, bool) {
	where := db.tableVendor
	if where == "" {
		where = table
	}
	if where == "" {
		where = providerID
	}
	if providerVendor(where) != "gemini" {
		return "", false
	}
	bare := strings.TrimPrefix(model, "google/")
	row, ok := priceRows["google/"+bare]
	if !ok {
		return "", false
	}
	if info := db.models[row]; info == nil || !info.Pricing.HasPricing() {
		return "", false
	}
	for _, name := range []string{model, bare, providerID + "/" + model, providerID + "/" + bare} {
		if name != row && db.priceOverridden[name] {
			return "", false
		}
	}
	return row, true
}

// FrontierCatalog returns a sorted copy of the canonical frontier and
// open-weight model catalog, preferring live pricing/limits and deprecation
// metadata from the active base table when present.
func FrontierCatalog() []*ModelInfo {
	base := BaseModels()
	out := make([]*ModelInfo, 0, len(frontierModelSpecs))
	for _, spec := range frontierModelSpecs {
		info := spec.toModelInfo(spec.ID, spec.Provider)
		if existing, ok := base[spec.ID]; ok && existing != nil {
			if existing.Pricing.HasPricing() {
				info.Pricing = existing.Pricing
			}
			if existing.MaxInputTokens > 0 {
				info.MaxInputTokens = existing.MaxInputTokens
			}
			if existing.MaxOutputTokens > 0 {
				info.MaxOutputTokens = existing.MaxOutputTokens
			}
			if existing.DeprecationDate != "" {
				info.DeprecationDate = existing.DeprecationDate
			}
		}
		// The bare row can be another service's (Vertex AI's Gemini).
		if row := base[spec.PriceRow]; row != nil && row.Pricing.HasPricing() {
			info.Pricing = row.Pricing
		}
		// The vendored table keys some vendors' models only under their
		// provider prefix ("xai/grok-4"), so a retirement it records there
		// must reach the catalog entry too.
		if info.DeprecationDate == "" && spec.Provider != "" {
			if qualified, ok := base[spec.Provider+"/"+spec.ID]; ok && qualified != nil && qualified.DeprecationDate != "" {
				info.DeprecationDate = qualified.DeprecationDate
			}
		}
		out = append(out, info)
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
