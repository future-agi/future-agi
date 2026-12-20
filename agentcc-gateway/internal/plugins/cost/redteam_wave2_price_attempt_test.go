package cost

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestWave2_P1_03_NegativeTokensClampedAndInclusiveCachedClamped(t *testing.T) {
	card := models.PriceCard{
		Prompt:     10e-6,
		Completion: 20e-6,
		CacheRead:  1e-6,
		WebSearch:  0.01,
		Source:     models.PriceSourceCatalog,
	}

	// Negative prompt/completion/webSearches must never reduce legitimate charges.
	neg := &models.Usage{
		PromptTokens:     -5000,
		CompletionTokens: 100,
		ServerToolUse:    &models.ServerToolUsage{WebSearchRequests: -3},
	}
	up, _, _, _, ok := PriceAttempt(byokAttempt(), neg, card, 0, 0)
	if !ok || up != 2000 {
		t.Fatalf("P1-03 negative token underbilling: got upstream=%d (ok=%v), want 2000 (100 completion * $20/M)", up, ok)
	}

	negComp := &models.Usage{
		PromptTokens:     100,
		CompletionTokens: -5000,
	}
	up, _, _, _, ok = PriceAttempt(byokAttempt(), negComp, card, 0, 0)
	if !ok || up != 1000 {
		t.Fatalf("P1-03 negative completion token underbilling: got upstream=%d (ok=%v), want 1000", up, ok)
	}

	// OpenAI-inclusive upstream reporting cached > prompt must clamp cached <= prompt
	// instead of falling back to Anthropic exclusive shape and double-billing 250 tokens.
	openaiAttempt := &models.Attempt{
		Provider:       "openai",
		CredentialType: models.CredentialBYOK,
	}
	overCached := &models.Usage{
		PromptTokens:        100,
		CompletionTokens:    0,
		PromptTokensDetails: rawDetails(t, map[string]int{"cached_tokens": 150}),
	}
	up, _, _, _, ok = PriceAttempt(openaiAttempt, overCached, card, 0, 0)
	// Clamped: 0 uncached + 100 cached * $1/M = 100 micros (NOT 100*10 + 150*1 = 1150 micros!).
	if !ok || up != 100 {
		t.Fatalf("P1-03 OpenAI cached>prompt double-bill: got upstream=%d (ok=%v), want 100", up, ok)
	}
}
