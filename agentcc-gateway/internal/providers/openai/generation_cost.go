package openai

import (
	"context"
	"errors"

	"github.com/futureagi/agentcc-gateway/internal/billing/inclusive"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

var errOtherKey = errors.New("this gateway does not have the key that made the call")

// GenerationCost asks OpenRouter once for the cost of a call that p made, in upstream
// micros (inclusive.HTTPAdapters.GenerationCost). Only the key that made the call may
// ask. After a change of the key the cost stays unknown here, but another replica can
// still have the old one.
func (p *Provider) GenerationCost(ctx context.Context, lookup models.CostLookup) (int64, error) {
	if lookup.Credential == "" || models.CredentialFingerprint(p.apiKey) != lookup.Credential {
		return 0, errOtherKey
	}
	return inclusive.HTTPAdapters{
		Client: p.httpClient, GenerationURL: p.baseURL + p.pathPrefix + "/generation",
		GenerationToken: func() string { return p.apiKey },
	}.GenerationCost(ctx, lookup.GenerationID)
}
