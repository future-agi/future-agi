package azure

import (
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// MediaOptions names the options that call can carry on Azure's own hosts beyond the
// fields that the gateway knows. all is for an entry whose owner asks for it.
func (p *Provider) MediaOptions(call models.MediaCall) (documented []string, all bool) {
	if p.passUnknownOptions {
		return nil, true
	}
	return common.AzureMediaOptions(p.baseURL, call), false
}
