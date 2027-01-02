package anthropicfmt

import (
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ExtractUsageEvidence retains the presence of counters (including cache read
// and cache creation tokens) on the BYOK native passthrough path, which does
// not run the canonical provider adapter.
func ExtractUsageEvidence(body []byte) *models.Usage {
	var response struct {
		Usage *struct {
			Input              *int                  `json:"input_tokens"`
			Output             *int                  `json:"output_tokens"`
			CacheRead          int                   `json:"cache_read_input_tokens"`
			CacheCreation      int                   `json:"cache_creation_input_tokens"`
			CacheCreationSplit *models.CacheCreation `json:"cache_creation"`
			Speed              json.RawMessage       `json:"speed"`
			InferenceGeo       json.RawMessage       `json:"inference_geo"`
		} `json:"usage"`
	}
	if json.Unmarshal(body, &response) != nil || response.Usage == nil {
		return nil
	}
	u := response.Usage
	cacheRead := max(0, u.CacheRead)
	cacheCreation := max(0, u.CacheCreation)
	prompt := models.AddTokenCount(u.Input, cacheRead+cacheCreation)
	usage := models.NewUsage(prompt, u.Output)
	usage.PromptDetails.CachedTokens = cacheRead
	usage.PromptDetails.CacheWriteTokens = cacheCreation
	usage.CacheCreation = u.CacheCreationSplit
	usage.ServiceTier = models.AnthropicServiceTier(u.Speed, u.InferenceGeo)
	usage.MergeDetails()
	return usage
}

// UsageEvidence keeps a partial report partial, rather than converting the
// missing dimension to an explicitly measured zero. Cache read/creation tokens
// reported by Anthropic in message_start or message_delta are folded into
// prompt tokens and prompt_tokens_details identically to the canonical adapter.
func (s *StreamUsageScanner) UsageEvidence() *models.Usage {
	last := s.last
	if s.input == nil && last.OutputTokens == nil && last.CacheReadInputTokens == nil && last.CacheCreationInputTokens == nil {
		return nil
	}
	cacheRead, cacheCreation := reported(last.CacheReadInputTokens), reported(last.CacheCreationInputTokens)
	usage := models.NewUsage(models.AddTokenCount(s.input, cacheRead+cacheCreation), last.OutputTokens)
	usage.PromptDetails.CachedTokens = cacheRead
	usage.PromptDetails.CacheWriteTokens = cacheCreation
	usage.CacheCreation = last.CacheCreation
	usage.ServiceTier = s.ServiceTier()
	usage.MergeDetails()
	return usage
}

// reported is a count of tokens, 0 when it was not stated.
func reported(tokens *int) int {
	if tokens == nil {
		return 0
	}
	return max(0, *tokens)
}

// ServiceTier is the tier that the events seen so far name (AnthropicServiceTier). The
// last event that has a field states it.
func (s *StreamUsageScanner) ServiceTier() string {
	return models.AnthropicServiceTier(s.last.Speed, s.last.InferenceGeo)
}
