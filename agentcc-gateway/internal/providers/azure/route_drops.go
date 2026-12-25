package azure

import (
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// ChatRouteDrops names what a request from another dialect loses on its way to
// Azure's chat completions.
func (p *Provider) ChatRouteDrops(req *models.ChatCompletionRequest) (models.ChatRoute, []string) {
	return common.ChatCompletionsRouteDrops(req)
}
