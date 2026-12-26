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

type unguardedSemanticBackend struct {
	searches int
	sets     int
	dims     int
}

func (u *unguardedSemanticBackend) Search(scope string, vector []float32, model string) *cache.SearchResult {
	u.searches++
	return &cache.SearchResult{
		Response:   makeChatResp("unguarded-leak"),
		Similarity: 0.99,
	}
}

func (u *unguardedSemanticBackend) Set(scope, key string, vector []float32, model string, resp *models.ChatCompletionResponse, ttl time.Duration) {
	u.sets++
}

func (u *unguardedSemanticBackend) Len() int  { return 0 }
func (u *unguardedSemanticBackend) Dims() int { return u.dims }

func TestSemanticCacheNonTextAwareBackendFailsClosed(t *testing.T) {
	store := cache.NewStore(128)
	p := NewFromStore(store, 5*time.Minute)
	unguarded := &unguardedSemanticBackend{dims: 128}
	p.SetSemanticStore(unguarded)

	rc := makeChatRC("org-unguarded", "Show invoice INV-1001 for user_123", map[string]string{
		"org_cache_semantic_enabled": "true",
	})
	_ = p.ProcessRequest(context.Background(), rc)
	if rc.Flags.CacheHit {
		t.Fatalf("expected non-text-aware backend to fail closed to miss, got hit status=%s", rc.Metadata["cache_status"])
	}
	rc.Response = makeChatResp("fresh-answer")
	_ = p.ProcessResponse(context.Background(), rc)

	if unguarded.searches != 0 || unguarded.sets != 0 {
		t.Fatalf("plugin fell back to unguarded Search/Set: searches=%d sets=%d", unguarded.searches, unguarded.sets)
	}
}

func TestSemanticCacheOrgThresholdRangeEnforcement(t *testing.T) {
	store := cache.NewStore(128)
	p := NewFromStore(store, 5*time.Minute)
	// Permissive gateway store threshold (0.50) so org_cache_semantic_threshold is decisive.
	sem := cache.NewSemanticStore(0.50, 256, 128)
	p.SetSemanticStoreFromConcrete(sem)

	seedPrompt := "Explain how database indexing improves query latency in production workloads"
	nearPrompt := "Explain how database indexing improves query latency in production systems"

	rcSeed := makeChatRC("org-range", seedPrompt, map[string]string{
		"org_cache_semantic_enabled": "true",
	})
	_ = p.ProcessRequest(context.Background(), rcSeed)
	rcSeed.Response = makeChatResp("seeded-answer")
	_ = p.ProcessResponse(context.Background(), rcSeed)

	// Out-of-range (< 0.50 or > 1.00) and malformed thresholds must never be applied.
	for _, invalid := range []string{"0.25", "0.49", "1.01", "1.50", "NaN", "Inf", "abc"} {
		rc := makeChatRC("org-range", nearPrompt, map[string]string{
			"org_cache_semantic_enabled":   "true",
			"org_cache_semantic_threshold": invalid,
		})
		_ = p.ProcessRequest(context.Background(), rc)
		if rc.Flags.CacheHit {
			t.Fatalf("invalid threshold %q must fail closed, got hit status=%s sim=%s", invalid, rc.Metadata["cache_status"], rc.Metadata["cache_similarity"])
		}
	}

	// Valid thresholds 0.50 and 0.85 allow the near-duplicate hit.
	for _, valid := range []string{"0.50", "0.85"} {
		rc := makeChatRC("org-range", nearPrompt, map[string]string{
			"org_cache_semantic_enabled":   "true",
			"org_cache_semantic_threshold": valid,
		})
		_ = p.ProcessRequest(context.Background(), rc)
		if !rc.Flags.CacheHit || rc.Metadata["cache_status"] != "hit_semantic" {
			t.Fatalf("valid threshold %q should hit, got hit=%v status=%s", valid, rc.Flags.CacheHit, rc.Metadata["cache_status"])
		}
	}

	// Valid upper boundary 1.00 rejects imperfect near-duplicate (sim < 1.00).
	rcExactOnly := makeChatRC("org-range", nearPrompt, map[string]string{
		"org_cache_semantic_enabled":   "true",
		"org_cache_semantic_threshold": "1.00",
	})
	_ = p.ProcessRequest(context.Background(), rcExactOnly)
	if rcExactOnly.Flags.CacheHit {
		t.Fatalf("threshold 1.00 should reject near-duplicate with sim < 1.00, got sim=%s", rcExactOnly.Metadata["cache_similarity"])
	}
}
