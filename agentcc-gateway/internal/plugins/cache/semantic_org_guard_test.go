package cache

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func mustJSONString(s string) json.RawMessage {
	b, _ := json.Marshal(s)
	return b
}

func makeChatRC(orgID, prompt string, meta map[string]string) *models.RequestContext {
	m := map[string]string{"key_org_id": orgID}
	for k, v := range meta {
		m[k] = v
	}
	return &models.RequestContext{
		Request: &models.ChatCompletionRequest{
			Model: "gpt-4o-mini",
			Messages: []models.Message{
				{Role: "user", Content: mustJSONString(prompt)},
			},
		},
		Metadata: m,
	}
}

func makeChatResp(content string) *models.ChatCompletionResponse {
	return &models.ChatCompletionResponse{
		ID:    "chatcmpl-test",
		Model: "gpt-4o-mini",
		Choices: []models.Choice{
			{Index: 0, Message: models.Message{Role: "assistant", Content: mustJSONString(content)}},
		},
	}
}

func TestSemanticCacheRespectsOrgOptInAndThreshold(t *testing.T) {
	store := cache.NewStore(100)
	sem := cache.NewSemanticStore(0.85, 100, 128)
	p := New(cache.NewMemoryBackend(store), 5*time.Minute)
	p.SetSemanticStoreFromConcrete(sem)

	// 1. With org_cache_semantic_enabled=false (the per-org default), semantic tier
	// must never store or serve another prompt's cached reply, while exact L1 still hits.
	rc1 := makeChatRC("org-a", "Summarize the quarterly operating metrics for our engineering team", map[string]string{
		"org_cache_semantic_enabled": "false",
	})
	_ = p.ProcessRequest(context.Background(), rc1)
	rc1.Response = makeChatResp("summary-1")
	_ = p.ProcessResponse(context.Background(), rc1)

	rc2 := makeChatRC("org-a", "Summarize the quarterly operating metrics for our engineering team please", map[string]string{
		"org_cache_semantic_enabled": "false",
	})
	_ = p.ProcessRequest(context.Background(), rc2)
	if rc2.Flags.CacheHit {
		t.Fatalf("expected miss when org_cache_semantic_enabled=false, got status=%s", rc2.Metadata["cache_status"])
	}

	rcExact := makeChatRC("org-a", "Summarize the quarterly operating metrics for our engineering team", map[string]string{
		"org_cache_semantic_enabled": "false",
	})
	_ = p.ProcessRequest(context.Background(), rcExact)
	if !rcExact.Flags.CacheHit || rcExact.Metadata["cache_status"] != "hit_exact" {
		t.Fatalf("expected exact L1 hit when org_cache_semantic_enabled=false, got hit=%v status=%s", rcExact.Flags.CacheHit, rcExact.Metadata["cache_status"])
	}

	// 2. With org_cache_semantic_enabled=true, a 2,000-char prompt differing only by an ID must MISS.
	padding := strings.Repeat("Please analyze the customer support transcript carefully and maintain strict factual accuracy. ", 22)
	promptA := padding + "Reply with exactly R3GR-CLEAN"
	promptB := padding + "Reply with exactly R3GR-CLEAN7"

	rcA := makeChatRC("org-b", promptA, map[string]string{
		"org_cache_semantic_enabled": "true",
	})
	_ = p.ProcessRequest(context.Background(), rcA)
	rcA.Response = makeChatResp("R3GR-CLEAN")
	_ = p.ProcessResponse(context.Background(), rcA)

	rcB := makeChatRC("org-b", promptB, map[string]string{
		"org_cache_semantic_enabled": "true",
	})
	_ = p.ProcessRequest(context.Background(), rcB)
	if rcB.Flags.CacheHit {
		t.Fatalf("expected miss for 2,000-char prompt differing by ID token, got status=%s", rcB.Metadata["cache_status"])
	}

	// 3. Per-org threshold allows hits above threshold and rejects below threshold.
	rcC := makeChatRC("org-c", "Explain how database indexing improves query latency in production workloads", map[string]string{
		"org_cache_semantic_enabled":   "true",
		"org_cache_semantic_threshold": "0.9999",
	})
	_ = p.ProcessRequest(context.Background(), rcC)
	rcC.Response = makeChatResp("indexing-answer")
	_ = p.ProcessResponse(context.Background(), rcC)

	rcD := makeChatRC("org-c", "Explain how database indexing improves query latency in production systems", map[string]string{
		"org_cache_semantic_enabled":   "true",
		"org_cache_semantic_threshold": "0.9999",
	})
	_ = p.ProcessRequest(context.Background(), rcD)
	if rcD.Flags.CacheHit {
		t.Fatalf("expected miss when org_cache_semantic_threshold=0.9999 exceeds similarity, got status=%s sim=%s", rcD.Metadata["cache_status"], rcD.Metadata["cache_similarity"])
	}

	rcE := makeChatRC("org-c", "Explain how database indexing improves query latency in production systems", map[string]string{
		"org_cache_semantic_enabled":   "true",
		"org_cache_semantic_threshold": "0.8500",
	})
	_ = p.ProcessRequest(context.Background(), rcE)
	if !rcE.Flags.CacheHit || rcE.Metadata["cache_status"] != "hit_semantic" {
		t.Fatalf("expected semantic hit when org_cache_semantic_threshold=0.8500 is met, got hit=%v status=%s", rcE.Flags.CacheHit, rcE.Metadata["cache_status"])
	}
}
