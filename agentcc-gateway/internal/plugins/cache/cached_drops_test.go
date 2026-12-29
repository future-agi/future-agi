package cache

import (
	"context"
	"encoding/json"
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestCarriage_PreservesAndRestoresCachedDrops(t *testing.T) {
	resp := &models.ChatCompletionResponse{
		ID:    "resp-1",
		Model: "gemini-3.8-flash",
		Choices: []models.Choice{{
			Index:        0,
			Message:      models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)},
			FinishReason: "stop",
		}},
	}

	stored := withCarriage(resp, models.RouteGemini, nil, []string{"thinking_unsupported"})
	if stored == nil || stored.Extra == nil {
		t.Fatal("expected carriage field on stored response")
	}

	// Simulate a cache hit whose primary model (gemini-4) had no thinking_unsupported drop.
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Request = &models.ChatCompletionRequest{
		Model:          "gemini-4-hydrogen",
		TranslatedFrom: "anthropic",
		Messages:       []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	}
	rc.MessagesThinkingIntent = models.MessagesThinkingIntent{Active: true, SentThinking: true}

	served := restoreCarriage(rc, stored)
	if served == nil {
		t.Fatal("expected served response")
	}
	if !slices.Contains(rc.TranslationDrops, "thinking_unsupported") {
		t.Fatalf("rc.TranslationDrops = %v, want thinking_unsupported restored", rc.TranslationDrops)
	}
	if got := rc.Metadata["translation_drops"]; got != "thinking_unsupported" {
		t.Fatalf("rc.Metadata[translation_drops] = %q, want thinking_unsupported", got)
	}
}

func TestCachePlugin_SkipsEmptyChoicesResponse(t *testing.T) {
	store := cache.NewStore(100)
	p := NewFromStore(store, 0)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Request = &models.ChatCompletionRequest{
		Model:    "gpt-4o-mini",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}},
	}
	rc.Metadata["cache_key"] = "test-empty-choices"
	rc.Metadata[cacheInitializedMetadata] = "true"
	rc.Response = &models.ChatCompletionResponse{
		ID:    "usage-only",
		Model: "gpt-4o-mini",
		Usage: &models.Usage{PromptTokens: 1, CompletionTokens: 1, TotalTokens: 2},
	}

	_ = p.ProcessResponse(context.Background(), rc)
	if _, found := store.Get("test-empty-choices"); found {
		t.Fatal("expected cache plugin not to store response with zero choices")
	}
}

func TestExtractLastUserMessage_ConcatenatesAllTextParts(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Messages: []models.Message{{
			Role: "user",
			Content: json.RawMessage(`[
				{"type":"text","text":"First part. "},
				{"type":"image_url","image_url":{"url":"https://example.com/a.png"}},
				{"type":"text","text":"Second part."}
			]`),
		}},
	}
	if got := extractLastUserMessage(req); got != "First part. Second part." {
		t.Fatalf("extractLastUserMessage = %q, want %q", got, "First part. Second part.")
	}
}
