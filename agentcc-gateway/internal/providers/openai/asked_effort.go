package openai

import (
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// hostsWithEffort are the APIs of OpenAI's form whose pages have reasoning_effort on chat
// completions. anyLevel is for those that take every level and put it in the words of the
// model themselves; the others are asked for one that the model has. only is a part of the
// names of the models that are asked, where not every one answers as before with a level.
var hostsWithEffort = []struct {
	host     string
	anyLevel bool
	only     string
}{
	{"api.openai.com", false, ""},  // https://developers.openai.com/api/docs/guides/reasoning
	{".api.openai.com", false, ""}, // the same in one region
	// Qwen writes what it thinks into the answer as soon as it has a level:
	// https://console.groq.com/docs/reasoning (reasoning_format)
	{"api.groq.com", false, "gpt-oss"},
	{"api.mistral.ai", false, ""},    // https://docs.mistral.ai/capabilities/reasoning
	{"api.eu.mistral.ai", false, ""}, // the same in one region
	{"api.deepseek.com", true, ""},   // https://api-docs.deepseek.com/guides/thinking_mode
	{"openrouter.ai", true, ""},      // https://openrouter.ai/docs/guides/best-practices/reasoning-tokens
}

// PlaceOfEffort says what the API behind this provider does with req, which has the
// reasoning_effort that its translated client asked for in other words.
func (p *Provider) PlaceOfEffort(req *models.ChatCompletionRequest) models.EffortPlace {
	for _, known := range hostsWithEffort {
		if common.VendorAt(p.baseURL, "known", known.host) == "" {
			continue
		}
		if !strings.Contains(strings.ToLower(req.Model), known.only) {
			return models.EffortPlace{}
		}
		if p.OutputLimitVendor() == "" {
			return models.EffortPlace{Takes: true, AnyLevel: known.anyLevel}
		}
		return OpenAIPlaceOfEffort(req, p.ChatNeedsResponses(req), p.ChatNeedsResponses(req.WithoutEffort()), p.overResponses())
	}
	return models.EffortPlace{}
}

// OpenAIPlaceOfEffort is PlaceOfEffort for a model of OpenAI, here or on Azure. over and
// before say whether req goes to the Responses API with the effort and without it.
func OpenAIPlaceOfEffort(req *models.ChatCompletionRequest, over, before bool, responses OverResponses) models.EffortPlace {
	return models.EffortPlace{
		Takes: takesSettingsBesideEffort(req) && (!over || before || responses.TakesAll(req)),
		// "Chat completions can refuse max": the pages of GPT-6, and Azure's.
		NoMax: !over,
		Moves: over && !before,
	}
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

// takesSettingsBesideEffort is false for a request with a temperature, a top_p or logprobs:
// OpenAI's models take these only while they do not reason, and refuse the request
// otherwise: https://developers.openai.com/api/docs/guides/latest-model
func takesSettingsBesideEffort(req *models.ChatCompletionRequest) bool {
	other := func(v *float64) bool { return v != nil && *v != 1 }
	return !other(req.Temperature) && !other(req.TopP) && (req.Logprobs == nil || !*req.Logprobs) && req.TopLogprobs == nil
}
