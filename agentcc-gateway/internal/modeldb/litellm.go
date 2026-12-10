package modeldb

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"time"
)

const (
	// BundledPricingAuditedDate is the ISO date (UTC) when litellm.json and
	// frontierModelSpecs were last audited against vendor price cards.
	BundledPricingAuditedDate = "2026-12-10"
	// BundledPricingMaxAge is the maximum age allowed in CI before bundled
	// model pricing data must be refreshed via scripts/update-litellm-pricing.sh.
	BundledPricingMaxAge = 90 * 24 * time.Hour
)

// CheckBundledPricingFreshness returns an error if the bundled litellm.json
// audit date is older than BundledPricingMaxAge at now (or malformed).
func CheckBundledPricingFreshness(now time.Time) error {
	audited, err := time.Parse(time.DateOnly, BundledPricingAuditedDate)
	if err != nil {
		return fmt.Errorf("invalid BundledPricingAuditedDate %q: %w", BundledPricingAuditedDate, err)
	}
	age := now.Sub(audited)
	if age > BundledPricingMaxAge {
		return fmt.Errorf("bundled litellm.json pricing audited %s is stale (%d days old, max %d days); refresh via scripts/update-litellm-pricing.sh",
			BundledPricingAuditedDate, int(age/(24*time.Hour)), int(BundledPricingMaxAge/(24*time.Hour)))
	}
	return nil
}

type liteLLMEntry struct {
	InputCostPerToken               float64  `json:"input_cost_per_token"`
	OutputCostPerToken              float64  `json:"output_cost_per_token"`
	CacheReadInputTokenCost         float64  `json:"cache_read_input_token_cost"`
	InputCostPerTokenBatches        float64  `json:"input_cost_per_token_batches"`
	OutputCostPerTokenBatches       float64  `json:"output_cost_per_token_batches"`
	OutputCostPerImage              float64  `json:"output_cost_per_image"`
	InputCostPerSecond              float64  `json:"input_cost_per_second"`
	InputCostPerCharacter           float64  `json:"input_cost_per_character"`
	Provider                        string   `json:"litellm_provider"`
	Mode                            string   `json:"mode"`
	MaxInputTokens                  float64  `json:"max_input_tokens"`
	MaxOutputTokens                 float64  `json:"max_output_tokens"`
	MaxTokens                       float64  `json:"max_tokens"`
	DeprecationDate                 string   `json:"deprecation_date"`
	SupportedRegions                []string `json:"supported_regions"`
	SupportsFunctionCalling         *bool    `json:"supports_function_calling"`
	SupportsParallelFunctionCalling bool     `json:"supports_parallel_function_calling"`
	SupportsVision                  *bool    `json:"supports_vision"`
	SupportsAudioInput              bool     `json:"supports_audio_input"`
	SupportsAudioOutput             bool     `json:"supports_audio_output"`
	SupportsPDFInput                bool     `json:"supports_pdf_input"`
	SupportsResponseSchema          *bool    `json:"supports_response_schema"`
	SupportsSystemMessages          bool     `json:"supports_system_messages"`
	SupportsPromptCaching           bool     `json:"supports_prompt_caching"`
	SupportsReasoning               bool     `json:"supports_reasoning"`
}

func parseLiteLLM(data []byte) (map[string]*ModelInfo, error) {
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(data, &raw); err != nil {
		return nil, fmt.Errorf("unmarshal litellm JSON: %w", err)
	}

	models := make(map[string]*ModelInfo, len(raw))
	skipped := 0

	for key, rawEntry := range raw {
		if key == "sample_spec" {
			continue
		}

		var entry liteLLMEntry
		if err := json.Unmarshal(rawEntry, &entry); err != nil {
			slog.Warn("skipping unparseable litellm entry", "key", key, "error", err)
			skipped++
			continue
		}

		mode := mapMode(entry.Mode)

		if isZeroPricing(mode, entry) {
			skipped++
			continue
		}

		maxOut := entry.MaxOutputTokens
		if maxOut == 0 {
			maxOut = entry.MaxTokens
		}

		m := &ModelInfo{
			ID:              key,
			Provider:        normalizeProvider(entry.Provider),
			Mode:            mode,
			MaxInputTokens:  int(entry.MaxInputTokens),
			MaxOutputTokens: int(maxOut),
			Pricing: PricingInfo{
				InputPerToken:       entry.InputCostPerToken,
				OutputPerToken:      entry.OutputCostPerToken,
				CachedInputPerToken: entry.CacheReadInputTokenCost,
				BatchInputPerToken:  entry.InputCostPerTokenBatches,
				BatchOutputPerToken: entry.OutputCostPerTokenBatches,
				OutputPerImage:      entry.OutputCostPerImage,
				InputPerSecond:      entry.InputCostPerSecond,
				InputPerCharacter:   entry.InputCostPerCharacter,
			},
			Capabilities: CapabilityFlags{
				FunctionCalling:   stated(entry.SupportsFunctionCalling),
				ParallelToolCalls: entry.SupportsParallelFunctionCalling,
				Vision:            stated(entry.SupportsVision),
				AudioInput:        entry.SupportsAudioInput,
				AudioOutput:       entry.SupportsAudioOutput,
				PDFInput:          entry.SupportsPDFInput,
				Streaming:         mode == ModeChat,
				ResponseSchema:    stated(entry.SupportsResponseSchema),
				SystemMessages:    entry.SupportsSystemMessages,
				PromptCaching:     entry.SupportsPromptCaching,
				Reasoning:         entry.SupportsReasoning,

				FunctionCallingUnstated: entry.SupportsFunctionCalling == nil,
				VisionUnstated:          entry.SupportsVision == nil,
				ResponseSchemaUnstated:  entry.SupportsResponseSchema == nil,
			},
			DeprecationDate: entry.DeprecationDate,
			Regions:         entry.SupportedRegions,
		}

		models[key] = m
	}

	slog.Info("parsed litellm pricing data", "loaded", len(models), "skipped", skipped)
	return models, nil
}

// stated reports a capability flag the table states as true.
func stated(flag *bool) bool {
	return flag != nil && *flag
}

func mapMode(s string) ModelMode {
	switch s {
	case "chat", "completion":
		return ModeChat
	case "embedding":
		return ModeEmbedding
	case "image_generation":
		return ModeImageGeneration
	case "audio_transcription":
		return ModeAudioTranscription
	case "audio_speech":
		return ModeAudioSpeech
	case "rerank":
		return ModeRerank
	case "moderation":
		return ModeModeration
	default:
		return ModeChat
	}
}

func normalizeProvider(p string) string {
	switch p {
	case "bedrock_converse":
		return "bedrock"
	case "vertex_ai", "vertex_ai_beta":
		return "vertex_ai"
	case "azure_ai":
		return "azure"
	default:
		return p
	}
}

func isZeroPricing(mode ModelMode, entry liteLLMEntry) bool {
	switch mode {
	case ModeChat:
		return entry.InputCostPerToken == 0
	case ModeEmbedding:
		return entry.InputCostPerToken == 0 && entry.OutputCostPerToken == 0
	default:
		return false
	}
}
