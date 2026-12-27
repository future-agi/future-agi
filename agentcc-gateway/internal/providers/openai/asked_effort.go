package openai

import (
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// hostsWithEffort are the APIs of OpenAI's form whose pages have reasoning_effort on chat
// completions. anyLevel is for those that take every level and put it in the words of the
// model themselves; the others are asked for one that the model has.
var hostsWithEffort = []struct {
	host     string
	anyLevel bool
}{
	{"api.openai.com", false},    // https://developers.openai.com/api/docs/guides/reasoning
	{".api.openai.com", false},   // the same in one region
	{"api.groq.com", false},      // https://console.groq.com/docs/reasoning
	{"api.mistral.ai", false},    // https://docs.mistral.ai/capabilities/reasoning
	{"api.eu.mistral.ai", false}, // the same in one region
	{"api.deepseek.com", true},   // https://api-docs.deepseek.com/guides/thinking_mode
	{"openrouter.ai", true},      // https://openrouter.ai/docs/guides/best-practices/reasoning-tokens
}

// TakesEffort reports whether the API behind this provider can be sent req with the
// reasoning_effort that it has, which its translated client asked for in other words, and
// whether the API takes any level.
func (p *Provider) TakesEffort(req *models.ChatCompletionRequest) (takes, anyLevel bool) {
	for _, known := range hostsWithEffort {
		if common.VendorAt(p.baseURL, "known", known.host) == "" {
			continue
		}
		if p.OutputLimitVendor() != "" && !TakesSettingsBesideEffort(req) {
			return false, false
		}
		return !p.ChatNeedsResponses(req) || p.ChatNeedsResponses(req.WithoutEffort()) || p.overResponses().TakesAll(req), known.anyLevel
	}
	return false, false
}

// DocumentsSettings reports whether the pages of this API have reasoning_effort, the one
// setting that the gateway adds here (server/added_parts.go).
func (p *Provider) DocumentsSettings() bool {
	for _, known := range hostsWithEffort {
		if common.VendorAt(p.baseURL, "known", known.host) != "" {
			return true
		}
	}
	return false
}

// TakesSettingsBesideEffort is false for a request with a temperature, a top_p or logprobs:
// OpenAI's models take these only while they do not reason, and refuse the request
// otherwise: https://developers.openai.com/api/docs/guides/latest-model
func TakesSettingsBesideEffort(req *models.ChatCompletionRequest) bool {
	other := func(v *float64) bool { return v != nil && *v != 1 }
	return !other(req.Temperature) && !other(req.TopP) && (req.Logprobs == nil || !*req.Logprobs) && req.TopLogprobs == nil
}
