package anthropic

import "github.com/futureagi/agentcc-gateway/internal/models"

// ChatRouteDrops names the chat settings that the translation to the Messages API
// leaves out, for the answer's x-agentcc-translation-drops header and the log.
func (p *Provider) ChatRouteDrops(req *models.ChatCompletionRequest) (models.ChatRoute, []string) {
	return p.route(), models.OmittedParams(p.route(), req)
}

// AddsParts reports whether a tool result goes out with more than it did before
// (server/added_parts.go).
func (p *Provider) AddsParts(req *models.ChatCompletionRequest) models.Added {
	return models.AddsParts(p.route(), req)
}

func (p *Provider) route() models.ChatRoute {
	if p.minimax {
		return models.RouteMiniMax
	}
	return models.RouteMessages
}
