package bedrock

import (
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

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

// DocumentsSettings reports whether this is Amazon's own server, whose pages say which
// models take the marks for a prompt cache and an effort (models.TakesCacheMarks,
// models.BedrockClaudeEffort). A schema has a rule of its own (DocumentsAnswerSchemas).
func (p *Provider) DocumentsSettings() bool {
	return common.VendorAt(p.baseURL, "bedrock", ".amazonaws.com") != ""
}
