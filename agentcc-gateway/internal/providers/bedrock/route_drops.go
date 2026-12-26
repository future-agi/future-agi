package bedrock

import "github.com/futureagi/agentcc-gateway/internal/models"

// ChatRouteDrops names the chat settings that the translation to Bedrock leaves
// out, for the answer's x-agentcc-translation-drops header and the log.
func (p *Provider) ChatRouteDrops(req *models.ChatCompletionRequest) (models.ChatRoute, []string) {
	return models.RouteBedrock, models.OmittedParams(models.RouteBedrock, req)
}

// AddsParts reports whether a tool result goes out with more than it did before
// (server/added_parts.go).
func (p *Provider) AddsParts(req *models.ChatCompletionRequest) models.Added {
	return models.AddsParts(models.RouteBedrock, req)
}
