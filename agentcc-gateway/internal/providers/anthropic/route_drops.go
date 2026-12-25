package anthropic

import "github.com/futureagi/agentcc-gateway/internal/models"

// ChatRouteDrops names the chat settings that the translation to the Messages API
// leaves out, for the answer's x-agentcc-translation-drops header and the log.
func (p *Provider) ChatRouteDrops(req *models.ChatCompletionRequest) (models.ChatRoute, []string) {
	if p.minimax {
		return models.RouteMiniMax, models.OmittedParams(models.RouteMiniMax, req)
	}
	return models.RouteMessages, models.OmittedParams(models.RouteMessages, req)
}
