package pricing

import (
	"context"
	"strings"
	"sync/atomic"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
)

// Pricer chains the token-based pricing sources. The first two keep Django's
// exact precedence (otel.py:calculate_cost_from_tokens): litellm table by
// exact model key, else per-org CustomAIModel. Between the two, a dotted name
// with no key of its own ("claude-sonnet-5.5") is priced from its hyphenated
// key ("claude-sonnet-5-5"); Django had no such step. A provider-prefixed
// name that both miss ("openai/gpt-4o") is then priced from the table's bare entry when
// the prefix is that entry's provider (Table.ProviderPrefixedCost); Django had
// no such step. For a span that came through OpenRouter, OpenRouterTokenCost
// tries the table's "openrouter/<slug>" entry just before that step.
// User-provided cost attributes, including a sender's billed cost
// (gen_ai.usage.*_cost), are handled UPSTREAM in adapter.DeriveHotKeys — by
// the time a caller asks a Pricer, the span had no cost attributes.
type Pricer struct {
	table  atomic.Pointer[Table] // swapped whole by SetTable when a synced catalogue arrives
	custom *CustomPricing        // nil when the collector runs without PG
}

func New(table *Table, custom *CustomPricing) *Pricer {
	p := &Pricer{custom: custom}
	p.table.Store(table)
	return p
}

// SetTable swaps the price table. In-flight calls finish on the old one.
func (p *Pricer) SetTable(t *Table) { p.table.Store(t) }

// TokenCost returns (cost, true) when priceable. Gate mirrors Django:
// `if model and (prompt_tokens > 0 or completion_tokens > 0)`.
func (p *Pricer) TokenCost(
	ctx context.Context, orgID, model string, promptTokens, completionTokens int32, projectID string,
) (float64, bool) {
	return p.tokenCost(ctx, orgID, model, promptTokens, completionTokens, false, projectID)
}

// OpenRouterTokenCost is TokenCost for a span that came through OpenRouter,
// whose model is an OpenRouter slug ("anthropic/claude-haiku-4.5"). After the
// exact table key and the org's own price miss, OpenRouter's rate for the
// slug (the table's "openrouter/<slug>" entry) is tried before the bare
// provider entry, so a slug like anthropic/claude-haiku-4.5, which has no
// same-provider bare key, is still priced.
func (p *Pricer) OpenRouterTokenCost(
	ctx context.Context, orgID, model string, promptTokens, completionTokens int32, projectID string,
) (float64, bool) {
	return p.tokenCost(ctx, orgID, model, promptTokens, completionTokens, true, projectID)
}

func (p *Pricer) tokenCost(
	ctx context.Context, orgID, model string, promptTokens, completionTokens int32, viaOpenRouter bool, projectID string,
) (float64, bool) {
	if model == "" || (promptTokens <= 0 && completionTokens <= 0) {
		return 0, false
	}
	table := p.table.Load()
	if c, ok := table.Cost(model, promptTokens, completionTokens); ok {
		return c, true
	}
	// A dotted version with no key of its own ("claude-sonnet-5.5") prices as
	// the hyphenated key ("claude-sonnet-5-5").
	if dashed := strings.ReplaceAll(model, ".", "-"); dashed != model {
		if c, ok := table.Cost(dashed, promptTokens, completionTokens); ok {
			return c, true
		}
	}
	if p.custom != nil && orgID != "" {
		// Use the resolved project, not the sender's project_type hint. Unknown
		// and non-Observe projects keep their existing custom estimate.
		types, _ := ctx.Value(projectTypesKey{}).(map[string]string)
		observe := types[projectID] == auth.ProjectTypeObserve
		// An org's own price for the exact name beats the prefix fallbacks.
		if c, ok := p.custom.Cost(ctx, orgID, model, promptTokens, completionTokens, observe); ok {
			return c, true
		}
	}
	if viaOpenRouter {
		if c, ok := table.OpenRouterCost(model, promptTokens, completionTokens); ok {
			return c, true
		}
	}
	return table.ProviderPrefixedCost(model, promptTokens, completionTokens)
}
