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

func (m *MemorySemanticBackend) Search(scope string, vector []float32, model string) *SearchResult {
	return m.store.Search(scope, vector, model)
}

func (m *MemorySemanticBackend) Set(scope, key string, vector []float32, model string, resp *models.ChatCompletionResponse, ttl time.Duration) {
	m.store.Set(scope, key, vector, model, resp, ttl)
}

func (m *MemorySemanticBackend) Len() int {
	return m.store.Len()
}

func (m *MemorySemanticBackend) Dims() int {
	return m.store.Dims()
}

// TextAwareSemanticBackend extends SemanticBackend so every semantic backend
// stores and verifies exact agreement on distinctive identifier/numeric tokens
// and fails closed (cache miss) on entries lacking guard metadata.
type TextAwareSemanticBackend interface {
	SearchWithText(scope, promptText string, vector []float32, model string) *SearchResult
	SetWithText(scope, key, promptText string, vector []float32, model string, resp *models.ChatCompletionResponse, ttl time.Duration)
}

var _ TextAwareSemanticBackend = (*MemorySemanticBackend)(nil)

func (m *MemorySemanticBackend) SearchWithText(scope, promptText string, vector []float32, model string) *SearchResult {
	return m.store.SearchWithText(scope, promptText, vector, model)
}

func (m *MemorySemanticBackend) SetWithText(scope, key, promptText string, vector []float32, model string, resp *models.ChatCompletionResponse, ttl time.Duration) {
	m.store.SetWithText(scope, key, promptText, vector, model, resp, ttl)
}
