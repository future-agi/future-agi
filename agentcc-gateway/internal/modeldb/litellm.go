package modeldb

import (
	"cmp"
	"encoding/json"
	"fmt"
	"log/slog"
	"math"
	"slices"
	"strings"
	"time"
)

const (
	// BundledPricingAuditedDate is the ISO date (UTC) when litellm.json and
	// frontierModelSpecs were last audited against vendor price cards.
	BundledPricingAuditedDate = "2026-12-27"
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

// editionDate is the day the catalogue in data was refreshed, as
// scripts/merge_pricing.py writes it, or "" when data does not say.
func editionDate(data []byte) string {
	var file struct {
		Spec struct {
			Audited string `json:"audited"`
		} `json:"sample_spec"`
	}
	if json.Unmarshal(data, &file) != nil {
		return ""
	}
	return file.Spec.Audited
}

type liteLLMEntry struct {
	above200kRates
	Input100k     *float64     `json:"input_cost_per_token_above_100k_tokens"`
	Output100k    *float64     `json:"output_cost_per_token_above_100k_tokens"`
	Read100k      *float64     `json:"cache_read_input_token_cost_above_100k_tokens"`
	Write100k     *float64     `json:"cache_creation_input_token_cost_above_100k_tokens"`
	HourWrite100k *float64     `json:"cache_creation_input_token_cost_above_1hr_above_100k_tokens"`
	Input128k     *float64     `json:"input_cost_per_token_above_128k_tokens"`
	Output128k    *float64     `json:"output_cost_per_token_above_128k_tokens"`
	Read128k      *float64     `json:"cache_read_input_token_cost_above_128k_tokens"`
	Write128k     *float64     `json:"cache_creation_input_token_cost_above_128k_tokens"`
	Input256k     *float64     `json:"input_cost_per_token_above_256k_tokens"`
	Output256k    *float64     `json:"output_cost_per_token_above_256k_tokens"`
	Read256k      *float64     `json:"cache_read_input_token_cost_above_256k_tokens"`
	Write256k     *float64     `json:"cache_creation_input_token_cost_above_256k_tokens"`
	Input272k     *float64     `json:"input_cost_per_token_above_272k_tokens"`
	Output272k    *float64     `json:"output_cost_per_token_above_272k_tokens"`
	Read272k      *float64     `json:"cache_read_input_token_cost_above_272k_tokens"`
	Write272k     *float64     `json:"cache_creation_input_token_cost_above_272k_tokens"`
	Input512k     *float64     `json:"input_cost_per_token_above_512k_tokens"`
	Output512k    *float64     `json:"output_cost_per_token_above_512k_tokens"`
	Read512k      *float64     `json:"cache_read_input_token_cost_above_512k_tokens"`
	Write512k     *float64     `json:"cache_creation_input_token_cost_above_512k_tokens"`
	Tiers         []promptTier `json:"tiered_pricing"`

	// OpenAI's longer write lifetime, in the place of Anthropic's hour.
	HalfDayWrite     *float64 `json:"cache_creation_input_token_cost_above_12hr"`
	HalfDayWrite272k *float64 `json:"cache_creation_input_token_cost_above_12hr_above_272k_tokens"`

	InputCostPerToken               float64  `json:"input_cost_per_token"`
	OutputCostPerToken              float64  `json:"output_cost_per_token"`
	CacheReadInputTokenCost         *float64 `json:"cache_read_input_token_cost"`
	CacheWriteInputTokenCost        *float64 `json:"cache_creation_input_token_cost"`
	HourWriteInputTokenCost         *float64 `json:"cache_creation_input_token_cost_above_1hr"`
	InputCostPerTokenBatches        float64  `json:"input_cost_per_token_batches"`
	OutputCostPerTokenBatches       float64  `json:"output_cost_per_token_batches"`
	OutputCostPerImage              float64  `json:"output_cost_per_image"`
	InputCostPerImage               float64  `json:"input_cost_per_image"`
	InputCostPerSecond              float64  `json:"input_cost_per_second"`
	InputCostPerCharacter           float64  `json:"input_cost_per_character"`
	InputCostPerQuery               float64  `json:"input_cost_per_query"`
	OCRCostPerPage                  float64  `json:"ocr_cost_per_page"`
	OutputCostPerSecond             float64  `json:"output_cost_per_second"`
	InputCostPerPixel               float64  `json:"input_cost_per_pixel"`
	OutputCostPerPixel              float64  `json:"output_cost_per_pixel"`
	InputCostPerImageToken          float64  `json:"input_cost_per_image_token"`
	OutputCostPerImageToken         float64  `json:"output_cost_per_image_token"`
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

// parseLiteLLM parses a LiteLLM-format catalogue. With strict, as for a
// fetched catalogue, an entry that states no rate the gateway reads is skipped
// instead of kept at zero: a download of the wrong shape must not price models
// at zero. An explicit 0 is a stated rate (a free price).
func parseLiteLLM(data []byte, strict ...bool) (map[string]*ModelInfo, error) {
	isStrict := len(strict) > 0 && strict[0]
	return loadLiteLLM(data, isStrict, nil)
}

// loadLiteLLM keeps zero-token declarations separate from the general model table.
func loadLiteLLM(data []byte, strict bool, zero priceDeclarations) (map[string]*ModelInfo, error) {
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

		if badRate(entry) {
			slog.Warn("skipping litellm entry with a negative or invalid rate", "key", key)
			skipped++
			continue
		}

		mode := mapMode(entry.Mode)
		if mode == ModeChat && IsSafetyClassifierModel(key) {
			mode = ModeModeration
		}
		if mode == ModeChat && isRealtimeAPIModel(key) {
			mode = ModeRealtime
		}

		if strict && !statesRate(rawEntry) {
			if zero != nil && declaredPrice(rawEntry, nil) == priceNonzero {
				zero[key] = priceDeclaration{raw: rawEntry, state: priceNonzero}
			}
			skipped++
			continue
		}

		if zero != nil {
			if mode == ModeChat || mode == ModeEmbedding || mode == ModeRealtime {
				state := priceNonzero
				if isZeroPricing(mode, entry) {
					state = declaredPrice(rawEntry, nil)
				}
				zero[key] = priceDeclaration{raw: rawEntry, state: state, readRate: entry.CacheReadInputTokenCost}
			} else if declaredPrice(rawEntry, nil) == priceNonzero {
				zero[key] = priceDeclaration{raw: rawEntry, state: priceNonzero}
			}
		}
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
				CachedInputPerToken: rateOr(entry.CacheReadInputTokenCost, 0),
				cachedInputSet:      entry.CacheReadInputTokenCost != nil,
				writeRate:           entry.CacheWriteInputTokenCost,
				hourWriteRate:       cmp.Or(entry.HourWriteInputTokenCost, entry.HalfDayWrite),
				tiers:               entry.promptTiers(),
				BatchInputPerToken:  entry.InputCostPerTokenBatches,
				BatchOutputPerToken: entry.OutputCostPerTokenBatches,
				OutputPerImage:      entry.OutputCostPerImage,
				InputPerImage:       entry.InputCostPerImage,
				InputPerSecond:      entry.InputCostPerSecond,
				InputPerCharacter:   entry.InputCostPerCharacter,
				InputPerQuery:       entry.InputCostPerQuery,
				PerPage:             entry.OCRCostPerPage,
				OutputPerSecond:     entry.OutputCostPerSecond,
				InputPerPixel:       entry.InputCostPerPixel,
				OutputPerPixel:      entry.OutputCostPerPixel,
				InputPerImageToken:  entry.InputCostPerImageToken,
				OutputPerImageToken: entry.OutputCostPerImageToken,
			},
			Capabilities: CapabilityFlags{
				FunctionCalling:   stated(entry.SupportsFunctionCalling),
				ParallelToolCalls: entry.SupportsParallelFunctionCalling,
				Vision:            stated(entry.SupportsVision),
				AudioInput:        entry.SupportsAudioInput,
				AudioOutput:       entry.SupportsAudioOutput,
				PDFInput:          entry.SupportsPDFInput,
				Streaming:         mode == ModeChat || mode == ModeRealtime,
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

// isRealtimeAPIModel is for OpenAI's Realtime models that the price table lists as chat.
// It is asked for the table's own names only: elsewhere the word can be in any name.
func isRealtimeAPIModel(key string) bool {
	name := key[strings.LastIndexByte(key, '/')+1:]
	return strings.HasPrefix(name, "gpt-4o-realtime-preview") || strings.HasPrefix(name, "gpt-4o-mini-realtime-preview") ||
		strings.HasPrefix(name, "gpt-realtime")
}

func mapMode(s string) ModelMode {
	switch s {
	case "chat", "completion":
		return ModeChat
	case "embedding":
		return ModeEmbedding
	case "realtime":
		return ModeRealtime
	case "image_generation", "image_edit":
		return ModeImageGeneration
	case "audio_transcription":
		return ModeAudioTranscription
	case "audio_speech":
		return ModeAudioSpeech
	case "rerank":
		return ModeRerank
	case "moderation":
		return ModeModeration
	// Mapped to chat, these were dropped as zero-priced chat models, so the
	// per-page, per-second and per-query prices never loaded.
	case "ocr":
		return ModeOCR
	case "video_generation":
		return ModeVideoGeneration
	case "search":
		return ModeSearch
	default:
		return ModeChat
	}
}

// safetyClassifierMarkers identify non-generative safety, prompt-injection,
// and content-moderation classifier models that vendors may expose on chat
// endpoints and therefore appear with mode "chat" in upstream catalogs.
var safetyClassifierMarkers = []string{
	"prompt-guard",
	"llama-guard",
	"llamaguard",
	"gpt-oss-safeguard",
	"granite-guardian",
	"content-safety",
	"shieldgemma",
	"omni-moderation",
	"text-moderation",
	"mistral-moderation",
}

// IsSafetyClassifierModel reports whether id names a non-generative safety,
// prompt-guard, or moderation classifier model that must not be selected as a
// general chat model.
func IsSafetyClassifierModel(id string) bool {
	lower := strings.ToLower(id)
	for _, marker := range safetyClassifierMarkers {
		if strings.Contains(lower, marker) {
			return true
		}
	}
	return false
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

func appendFlatTier(tiers []promptTier, threshold float64, in, out, read, write, hourWrite *float64) []promptTier {
	if in == nil && out == nil && read == nil && write == nil && hourWrite == nil {
		return tiers
	}
	return append(tiers, promptTier{[2]float64{threshold, math.Inf(1)}, in, out, read, write, hourWrite})
}

func (e *liteLLMEntry) promptTiers() []promptTier {
	var tiers []promptTier
	tiers = appendFlatTier(tiers, 100_000, e.Input100k, e.Output100k, e.Read100k, e.Write100k, e.HourWrite100k)
	tiers = appendFlatTier(tiers, 128_000, e.Input128k, e.Output128k, e.Read128k, e.Write128k, nil)
	tiers = appendFlatTier(tiers, 200_000, e.Input, e.Output, e.Read, e.Write, e.HourWrite)
	tiers = appendFlatTier(tiers, 256_000, e.Input256k, e.Output256k, e.Read256k, e.Write256k, nil)
	tiers = appendFlatTier(tiers, 272_000, e.Input272k, e.Output272k, e.Read272k, e.Write272k, e.HalfDayWrite272k)
	tiers = appendFlatTier(tiers, 512_000, e.Input512k, e.Output512k, e.Read512k, e.Write512k, nil)
	return append(tiers, openEnded(e.Tiers)...)
}

// openEnded is listed with a last tier that has no end. A list ends it at the
// model's context, and a prompt counted a little above that (a file of unknown
// size is counted whole) would fall back to the rates of a short one.
func openEnded(listed []promptTier) []promptTier {
	tiers := slices.Clone(listed)
	last := -1
	for i, t := range tiers {
		if last < 0 || t.Range[1] > tiers[last].Range[1] {
			last = i
		}
	}
	if last >= 0 {
		tiers[last].Range[1] = math.Inf(1)
	}
	return tiers
}

// rates are e's rate fields: every price the gateway reads from an entry.
func (e *liteLLMEntry) rates() []*float64 {
	rates := []*float64{
		&e.InputCostPerToken, &e.OutputCostPerToken, e.CacheReadInputTokenCost,
		e.CacheWriteInputTokenCost, e.HourWriteInputTokenCost,
		e.Input, e.Output, e.Read, e.Write, e.HourWrite,
		&e.InputCostPerTokenBatches, &e.OutputCostPerTokenBatches,
		&e.OutputCostPerImage, &e.InputCostPerImage, &e.InputCostPerSecond,
		&e.InputCostPerCharacter, &e.InputCostPerQuery, &e.OCRCostPerPage,
		&e.OutputCostPerSecond, &e.InputCostPerPixel, &e.OutputCostPerPixel,
		&e.InputCostPerImageToken, &e.OutputCostPerImageToken,
		e.Input100k, e.Output100k, e.Read100k, e.Write100k, e.HourWrite100k,
		e.Input128k, e.Output128k, e.Read128k, e.Write128k,
		e.Input256k, e.Output256k, e.Read256k, e.Write256k,
		e.Input272k, e.Output272k, e.Read272k, e.Write272k, e.HalfDayWrite, e.HalfDayWrite272k,
		e.Input512k, e.Output512k, e.Read512k, e.Write512k,
	}
	for _, t := range e.Tiers {
		rates = append(rates, t.Input, t.Output, t.Read, t.Write, t.HourWrite)
	}
	return rates
}

// badRate reports a negative or non-finite value in any rate the gateway reads.
// A rate that is absent is 0 and fine; an explicit 0 is a free price.
func badRate(e liteLLMEntry) bool {
	for _, r := range e.rates() {
		if r != nil && (*r < 0 || math.IsNaN(*r) || math.IsInf(*r, 0)) {
			return true
		}
	}
	return false
}

// statesRate reports whether an entry states any rate the gateway reads. An
// explicit 0 counts; an absent or null rate does not.
func statesRate(raw json.RawMessage) bool {
	var probe liteLLMEntry
	// JSON has no NaN, so a scalar rate still NaN after decoding was not stated.
	for _, r := range probe.rates() {
		if r != nil {
			*r = math.NaN()
		}
	}
	if json.Unmarshal(raw, &probe) != nil {
		return false
	}
	for _, r := range probe.rates() {
		if r != nil && !math.IsNaN(*r) {
			return true
		}
	}
	return false
}

func isZeroPricing(mode ModelMode, entry liteLLMEntry) bool {
	switch mode {
	case ModeChat, ModeRealtime:
		return entry.InputCostPerToken == 0
	case ModeEmbedding:
		return entry.InputCostPerToken == 0 && entry.OutputCostPerToken == 0
	default:
		return false
	}
}
