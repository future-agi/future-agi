package cohere

import "github.com/futureagi/agentcc-gateway/internal/models"

// ChatRouteDrops names the chat settings that the translation to Cohere's chat API
// leaves out, for the answer's x-agentcc-translation-drops header and the log.
func (p *Provider) ChatRouteDrops(req *models.ChatCompletionRequest) (models.ChatRoute, []string) {
	return models.RouteCohere, models.OmittedParams(models.RouteCohere, req)
}
