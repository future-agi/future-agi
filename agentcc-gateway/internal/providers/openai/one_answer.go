package openai

import (
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Four providers of this format make one answer, however many a request asks for with
// n. OpenRouter, DeepSeek and Perplexity do not document the field and read over it, so
// it goes out as the caller wrote it. Groq answers 400 to any other number than 1:
// https://console.groq.com/docs/api-reference
//
//   - https://openrouter.ai/openapi.yaml (ChatRequest)
//   - https://api-docs.deepseek.com/api/create-chat-completion
//   - https://docs.perplexity.ai/api-reference/chat-completions-post
//
// Such a request is answered with the one answer, and the header
// x-agentcc-translation-drops names n.
var oneAnswerHosts = map[string]string{"openrouter": openRouterHost, "groq": groqHost, "deepseek": "api.deepseek.com", "perplexity": perplexityAPIHost}

const groqHost = "api.groq.com"

// makesOneAnswer goes by the provider's type and address, never by its name.
func (p *Provider) makesOneAnswer() bool {
	for kind, host := range oneAnswerHosts {
		if p.isAt(kind, host) {
			return true
		}
	}
	return p.UsesOpenRouter()
}

func (p *Provider) isAt(kind, host string) bool {
	return strings.EqualFold(strings.TrimSpace(p.configType), kind) || p.baseURLHost == host || strings.HasSuffix(p.baseURLHost, "."+host)
}

func asksForMore(req *models.ChatCompletionRequest) bool { return req.N != nil && *req.N > 1 }

// noteOneAnswer is drops, the names of what a request loses on its way, with n among
// them when it is answered with one answer instead of several.
func (p *Provider) noteOneAnswer(req *models.ChatCompletionRequest, drops []string) []string {
	if !asksForMore(req) || !p.makesOneAnswer() || slices.Contains(drops, "n") {
		return drops
	}
	return append(drops, "n")
}
