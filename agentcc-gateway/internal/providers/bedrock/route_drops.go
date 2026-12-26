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
func (p *Provider) AddsParts(req *models.ChatCompletionRequest) bool {
	return models.AddsParts(models.RouteBedrock, req)
}

// DocumentsAnswerSchemas implements providers.DocumentsAnswerSchemas. The models that
// have none are in models.LacksAnswerSchemas:
// https://docs.aws.amazon.com/bedrock/latest/userguide/structured-output.html
func (p *Provider) DocumentsAnswerSchemas() bool {
	return common.VendorAt(p.baseURL, "amazon", ".amazonaws.com") != ""
}
