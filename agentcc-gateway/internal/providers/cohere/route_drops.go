package cohere

import (
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// ChatRouteDrops names the chat settings that the translation to Cohere's chat API
// leaves out, for the answer's x-agentcc-translation-drops header and the log.
func (p *Provider) ChatRouteDrops(req *models.ChatCompletionRequest) (models.ChatRoute, []string) {
	return models.RouteCohere, models.OmittedParams(models.RouteCohere, req)
}

// AddsSchema reports whether a chat client's schema goes out, which was left out
// before, and AddsParts whether pictures do (server/added_parts.go).
func (p *Provider) AddsSchema(req *models.ChatCompletionRequest) bool {
	return req.TranslatedFrom == "" && models.CohereAnswerSchema(req) != nil
}

func (p *Provider) AddsParts(req *models.ChatCompletionRequest) models.Added {
	return models.AddsParts(models.RouteCohere, req)
}

// DocumentsAnswerSchemas implements providers.DocumentsAnswerSchemas:
// https://docs.cohere.com/docs/structured-outputs
func (p *Provider) DocumentsAnswerSchemas() bool {
	return common.VendorAt(p.baseURL, "cohere", "api.cohere.com", "api.cohere.ai") != ""
}
