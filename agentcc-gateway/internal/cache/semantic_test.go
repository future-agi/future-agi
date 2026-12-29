package cache

import (
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func testResponse(content string) *models.ChatCompletionResponse {
	return &models.ChatCompletionResponse{
		ID:    "resp-" + content,
		Model: "gpt-4o",
	}
}

// --- SemanticStore ---

func TestSemanticStore_SetAndSearch(t *testing.T) {
	s := NewSemanticStore(100)
	s.Set(NoOrgScope, "key1", "what is the capital of France", "gpt-4o", testResponse("paris"), 5*time.Minute)

	result := s.Search(NoOrgScope, "What is the capital of France.", "gpt-4o")
	if result == nil {
		t.Fatal("should find the response cached for the same words")
	}
	if result.ID != "resp-paris" {
		t.Errorf("response ID = %q", result.ID)
	}
}

func TestSemanticStore_ModelMismatch(t *testing.T) {
	s := NewSemanticStore(100)
	s.Set(NoOrgScope, "key1", "what is the capital of France", "gpt-4o", testResponse("test"), 5*time.Minute)

	// Search with different model.
	result := s.Search(NoOrgScope, "what is the capital of France", "gpt-3.5-turbo")
	if result != nil {
		t.Error("different model should not match")
	}
}

func TestSemanticStore_OtherText(t *testing.T) {
	s := NewSemanticStore(100)
	s.Set(NoOrgScope, "key1", "what is the capital of France", "gpt-4o", testResponse("test"), 5*time.Minute)

	if resp := s.Search(NoOrgScope, "what is the capital of Spain", "gpt-4o"); resp != nil {
		t.Error("another question should not match")
	}
}

func TestSemanticStore_Expiration(t *testing.T) {
	s := NewSemanticStore(100)
	s.Set(NoOrgScope, "key1", "test", "gpt-4o", testResponse("test"), 1*time.Millisecond)

	time.Sleep(5 * time.Millisecond)
	result := s.Search(NoOrgScope, "test", "gpt-4o")
	if result != nil {
		t.Error("expired entry should not match")
	}
}

func TestSemanticStore_Dedup(t *testing.T) {
	s := NewSemanticStore(100)

	s.Set(NoOrgScope, "key1", "test", "gpt-4o", testResponse("first"), 5*time.Minute)
	s.Set(NoOrgScope, "key1", "test", "gpt-4o", testResponse("second"), 5*time.Minute)

	if s.Len() != 1 {
		t.Errorf("dedup should keep 1 entry, got %d", s.Len())
	}

	result := s.Search(NoOrgScope, "test", "gpt-4o")
	if result == nil || result.ID != "resp-second" {
		t.Error("should return updated response")
	}
}

func TestSemanticStore_LRUEviction(t *testing.T) {
	s := NewSemanticStore(3)

	for i := 0; i < 5; i++ {
		s.Set(NoOrgScope, "key"+string(rune('0'+i)), "entry "+string(rune('a'+i)), "gpt-4o", testResponse("test"), 5*time.Minute)
	}

	if s.Len() > 3 {
		t.Errorf("should evict to max size, got %d", s.Len())
	}
}

func TestSemanticStore_Len(t *testing.T) {
	s := NewSemanticStore(100)
	if s.Len() != 0 {
		t.Error("empty store should have length 0")
	}
	s.Set(NoOrgScope, "key1", "test", "gpt-4o", testResponse("test"), 5*time.Minute)
	if s.Len() != 1 {
		t.Errorf("length = %d", s.Len())
	}
}

func TestSemanticStore_Defaults(t *testing.T) {
	s := NewSemanticStore(0)
	if s.maxSize != 50000 {
		t.Errorf("default maxSize = %d", s.maxSize)
	}
}

func TestSemanticStore_NilResponse(t *testing.T) {
	s := NewSemanticStore(100)
	s.Set(NoOrgScope, "key1", "test", "gpt-4o", nil, 5*time.Minute)
	if s.Len() != 0 {
		t.Error("nil response should not be stored")
	}
}

func TestSemanticStore_ZeroTTL(t *testing.T) {
	s := NewSemanticStore(100)
	s.Set(NoOrgScope, "key1", "test", "gpt-4o", testResponse("test"), 0)
	if s.Len() != 0 {
		t.Error("zero TTL should not be stored")
	}
}

func TestSemanticStore_Concurrent(t *testing.T) {
	s := NewSemanticStore(1000)
	var wg sync.WaitGroup
	n := 100
	wg.Add(n * 2)
	for i := 0; i < n; i++ {
		go func(idx int) {
			defer wg.Done()
			s.Set(NoOrgScope, "key"+string(rune(idx)), "concurrent test entry", "gpt-4o", testResponse("test"), 5*time.Minute)
		}(i)
		go func() {
			defer wg.Done()
			s.Search(NoOrgScope, "concurrent test entry", "gpt-4o")
		}()
	}
	wg.Wait()
}
