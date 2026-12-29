package cache

import (
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// MemorySemanticBackend wraps the existing in-memory SemanticStore as a SemanticBackend.
type MemorySemanticBackend struct {
	store *SemanticStore
}

// NewMemorySemanticBackend wraps an existing SemanticStore.
func NewMemorySemanticBackend(s *SemanticStore) *MemorySemanticBackend {
	return &MemorySemanticBackend{store: s}
}

func (m *MemorySemanticBackend) Search(scope, text, model string) *models.ChatCompletionResponse {
	return m.store.Search(scope, text, model)
}

func (m *MemorySemanticBackend) Set(scope, key, text, model string, resp *models.ChatCompletionResponse, ttl time.Duration) {
	m.store.Set(scope, key, text, model, resp, ttl)
}

func (m *MemorySemanticBackend) Len() int {
	return m.store.Len()
}
