package sources

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
)

func TestVercelSnapshotIdsResolveToCanonical(t *testing.T) {
	models, _, err := BundledVercel()
	if err != nil {
		t.Fatalf("BundledVercel: %v", err)
	}
	if len(models) == 0 {
		t.Fatal("empty bundled Vercel snapshot")
	}

	// Verify representative Vercel IDs across every differing vendor slug and
	// model-name convention resolve to their OpenRouter canonical IDs, and
	// that every ID in the bundled snapshot resolves idempotently.
	cases := []struct {
		vercelID string
		want     string
	}{
		{"openai/gpt-4o", "openai/gpt-4o"},
		{"anthropic/claude-sonnet-4.5", "anthropic/claude-sonnet-4.5"},
		{"google/gemini-2.5-pro", "google/gemini-2.5-pro"},
		{"google/gemini-3-flash", "google/gemini-3-flash-preview"},
		{"alibaba/qwen3.6-plus", "qwen/qwen3.6-plus"},
		{"alibaba/qwen-3-14b", "qwen/qwen3-14b"},
		{"alibaba/qwen-3-30b", "qwen/qwen3-30b-a3b"},
		{"alibaba/qwen-3-32b", "qwen/qwen3-32b"},
		{"alibaba/qwen3-coder-30b-a3b", "qwen/qwen3-coder-30b-a3b-instruct"},
		{"amazon/nova-pro", "amazon/nova-pro-v1"},
		{"amazon/nova-lite", "amazon/nova-lite-v1"},
		{"amazon/nova-micro", "amazon/nova-micro-v1"},
		{"amazon/nova-2-lite", "amazon/nova-2-lite-v1"},
		{"meta/llama-4-maverick", "meta-llama/llama-4-maverick"},
		{"meta/llama-4-scout", "meta-llama/llama-4-scout"},
		{"meta/llama-3.3-70b", "meta-llama/llama-3.3-70b-instruct"},
		{"meta/llama-3.1-70b", "meta-llama/llama-3.1-70b-instruct"},
		{"meta/llama-3.1-8b", "meta-llama/llama-3.1-8b-instruct"},
		{"mistral/mistral-nemo", "mistralai/mistral-nemo"},
		{"mistral/ministral-8b", "mistralai/ministral-8b-2512"},
		{"spacexai/grok-4.6", "x-ai/grok-4.6"},
		{"zai/glm-5", "z-ai/glm-5"},
		{"zai/glm-4.7", "z-ai/glm-4.7"},
	}
	for _, tc := range cases {
		if _, ok := models[tc.vercelID]; !ok {
			t.Fatalf("bundled Vercel snapshot does not contain expected model %q", tc.vercelID)
		}
		if got := catalog.Canonical("vercel", tc.vercelID); got != tc.want {
			t.Errorf("Canonical(vercel, %q) = %q, want %q", tc.vercelID, got, tc.want)
		}
		if got := catalog.ManagedCanonical("vercel", tc.vercelID); got != tc.want {
			t.Errorf("ManagedCanonical(vercel, %q) = %q, want %q", tc.vercelID, got, tc.want)
		}
	}

	// Historical alias mappings stay stable even after an upstream model retires.
	if got := catalog.Canonical("vercel", "mistral/codestral"); got != "mistralai/codestral-2508" {
		t.Errorf("Canonical(vercel, mistral/codestral) = %q, want mistralai/codestral-2508", got)
	}
	if got := catalog.ManagedCanonical("vercel", "mistral/codestral"); got != "mistralai/codestral-2508" {
		t.Errorf("ManagedCanonical(vercel, mistral/codestral) = %q, want mistralai/codestral-2508", got)
	}

	// Non-qwen Alibaba models and non-llama Meta models keep their own vendor.
	if got := catalog.Canonical("vercel", "meta/muse-spark-open"); got != "meta/muse-spark-open" {
		t.Errorf("Canonical(vercel, meta/muse-spark-open) = %q, want meta/muse-spark-open", got)
	}
	if got := catalog.Canonical("vercel", "alibaba/wan-v2.6-t2v"); got != "alibaba/wan-v2.6-t2v" {
		t.Errorf("Canonical(vercel, alibaba/wan-v2.6-t2v) = %q, want alibaba/wan-v2.6-t2v", got)
	}

	// Every model in the bundled Vercel snapshot resolves to a non-empty,
	// idempotent canonical ID.
	for id := range models {
		canon := catalog.Canonical("vercel", id)
		if canon == "" {
			t.Errorf("Canonical(vercel, %q) is empty", id)
			continue
		}
		if again := catalog.Canonical("any", canon); again != canon {
			t.Errorf("Canonical not idempotent for %q: %q -> %q", id, canon, again)
		}
	}
}
