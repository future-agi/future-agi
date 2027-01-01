package cache

import (
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Backend is the pluggable interface for exact-match (L1) cache backends.
// All implementations must be safe for concurrent use.
type Backend interface {
	// Get retrieves a cached response by key. Returns nil, false on miss/expiry/error.
	Get(key string) (*models.ChatCompletionResponse, bool)

	// Set stores a response with the given TTL.
	Set(key string, resp *models.ChatCompletionResponse, ttl time.Duration)

	// Delete removes a cache entry.
	Delete(key string)
}

// SemanticBackend is the pluggable interface for the text-match (L2) cache
// backends, partitioned by scope so that a search never crosses tenants. The
// layer keeps its configuration name, "semantic", but compares no meanings:
// two texts match when their TextTokens are equal.
type SemanticBackend interface {
	// Search returns the cached response of an entry with the same text
	// (see TextToken) and model stored under scope, or nil. It must never
	// return an entry stored under a different scope: scope is the tenant
	// boundary (see OrgScope).
	Search(scope, text, model string) *models.ChatCompletionResponse

	// Set stores the response to text under scope.
	Set(scope, key, text, model string, resp *models.ChatCompletionResponse, ttl time.Duration)

	// Len returns the number of entries.
	Len() int
}
