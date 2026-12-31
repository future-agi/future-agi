package cache

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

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

// seedAndAsk stores the answer to seed, then asks prompt, both with meta.
func seedAndAsk(p *Plugin, seed, prompt string, meta map[string]string) *models.RequestContext {
	rc := makeChatRC("org-a", seed, meta)
	p.ProcessRequest(context.Background(), rc)
	rc.Response = makeChatResp("answer")
	p.ProcessResponse(context.Background(), rc)

	rc = makeChatRC("org-a", prompt, meta)
	p.ProcessRequest(context.Background(), rc)
	return rc
}

// With org_cache_semantic_enabled=false (an org that turned it off) the text
// match neither stores nor serves, while the exact layer still hits.
func TestSemanticCacheRespectsOrgOptIn(t *testing.T) {
	const prompt = "Summarize the quarterly operating metrics for our engineering team"
	off := map[string]string{"org_cache_semantic_enabled": "false"}
	p, _, sem := newTestSemanticPlugin()
	if rc := seedAndAsk(p, prompt, prompt+".", off); rc.Flags.CacheHit || sem.Len() != 0 {
		t.Fatalf("status %q with %d entries in the semantic layer, want a miss and none", rc.Metadata["cache_status"], sem.Len())
	}
	if rc := seedAndAsk(p, prompt, prompt, off); rc.Metadata["cache_status"] != "hit_exact" {
		t.Fatalf("status %q, want hit_exact", rc.Metadata["cache_status"])
	}
}

// Stored settings may hold any threshold. It has no effect: a low one lets no
// other question through, and 1.00 does not stop the same one.
func TestSemanticCacheOrgThresholdHasNoEffect(t *testing.T) {
	padding := strings.Repeat("Please analyze the customer support transcript carefully and maintain strict factual accuracy. ", 22)
	for _, threshold := range []string{"", "0.50", "0.85", "1.00", "0.25", "NaN", "abc"} {
		meta := map[string]string{"org_cache_semantic_enabled": "true"}
		if threshold != "" {
			meta["org_cache_semantic_threshold"] = threshold
		}
		p, _, _ := newTestSemanticPlugin()
		if rc := seedAndAsk(p, padding+"Name the biggest risk", padding+"Name the smallest risk", meta); rc.Flags.CacheHit {
			t.Errorf("threshold %q: another question was served the stored answer", threshold)
		}
		if rc := seedAndAsk(p, "Explain database indexes", "explain database indexes.", meta); rc.Metadata["cache_status"] != "hit_semantic" {
			t.Errorf("threshold %q: status %q for the same words, want hit_semantic", threshold, rc.Metadata["cache_status"])
		}
	}
}
