package server

import (
	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// keyAllowsProvider applies the key's allowed-provider patterns, which the
// auth plugin records on the request, to provider. A key without a provider
// list allows every provider. Pattern rules are those of authpkg.MatchPatterns.
func keyAllowsProvider(rc *models.RequestContext, provider string) bool {
	allowed, ok := rc.Metadata["auth_allowed_providers"]
	if !ok {
		return true
	}
	patterns := splitCSV(allowed)
	if len(patterns) == 0 {
		// A list was set but holds no usable entry: keep failing closed.
		return false
	}
	return authpkg.MatchPatterns(patterns, provider)
}
