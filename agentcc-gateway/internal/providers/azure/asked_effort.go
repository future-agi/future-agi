package azure

import (
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

// minAPIVersionEffort is the first that has reasoning_effort:
// https://learn.microsoft.com/en-us/azure/ai-foundry/openai/how-to/reasoning
const minAPIVersionEffort = "2024-12-01-preview"

// PlaceOfEffort is openai.Provider's, for a deployment that has the name of its model.
func (p *Provider) PlaceOfEffort(req *models.ChatCompletionRequest) models.EffortPlace {
	if !p.DocumentsSettings() {
		return models.EffortPlace{}
	}
	return openai.OpenAIPlaceOfEffort(req, p.goesOverResponses(req), p.goesOverResponses(req.WithoutEffort()), p.overResponses(nil))
}

// DocumentsSettings is openai.Provider's.
func (p *Provider) DocumentsSettings() bool {
	return p.apiVersion >= minAPIVersionEffort && p.OutputLimitVendor() != ""
}
