package anthropicfmt

import (
	"bytes"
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
	var prompt, completion *int
	if in, found := firstUsageField(s.head, "input_tokens"); found {
		prompt = &in
	}
	if out, found := lastUsageField(s.tail, "output_tokens"); found {
		completion = &out
	}
	cacheRead, hasCacheRead := lastUsageField(s.tail, "cache_read_input_tokens")
	if !hasCacheRead {
		cacheRead, hasCacheRead = firstUsageField(s.head, "cache_read_input_tokens")
	}
	cacheCreation, hasCacheCreation := lastUsageField(s.tail, "cache_creation_input_tokens")
	if !hasCacheCreation {
		cacheCreation, hasCacheCreation = firstUsageField(s.head, "cache_creation_input_tokens")
	}
	if prompt == nil && completion == nil && !hasCacheRead && !hasCacheCreation {
		return nil
	}
	if cacheRead < 0 {
		cacheRead = 0
	}
	if cacheCreation < 0 {
		cacheCreation = 0
	}
	prompt = models.AddTokenCount(prompt, cacheRead+cacheCreation)
	usage := models.NewUsage(prompt, completion)
	usage.PromptDetails.CachedTokens = cacheRead
	usage.PromptDetails.CacheWriteTokens = cacheCreation
	if split := lastCacheCreation(s.tail); split != nil {
		usage.CacheCreation = split
	} else if split := firstCacheCreation(s.head); split != nil {
		usage.CacheCreation = split
	}
	usage.ServiceTier = s.ServiceTier()
	usage.MergeDetails()
	return usage
}

// ServiceTier is the tier that the events seen so far name (AnthropicServiceTier). The
// last event that has a field states it.
func (s *StreamUsageScanner) ServiceTier() string {
	var speed, geo json.RawMessage
	for _, buf := range [][]byte{s.head, s.tail} {
		for _, data := range sseDataLines(buf) {
			if !bytes.Contains(data, []byte(`"speed"`)) && !bytes.Contains(data, []byte(`"inference_geo"`)) {
				continue
			}
			var ev usageEvent
			if json.Unmarshal(data, &ev) != nil {
				continue
			}
			for _, u := range []usageFields{ev.Message.Usage, ev.Usage} {
				speed, geo = models.LaterText(speed, u.Speed), models.LaterText(geo, u.InferenceGeo)
			}
		}
	}
	return models.AnthropicServiceTier(speed, geo)
}
