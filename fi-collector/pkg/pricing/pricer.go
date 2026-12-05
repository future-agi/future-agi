package pricing

import (
	"context"
	"regexp"
	"strings"
	"sync/atomic"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
)

// Pricer chains the token-based pricing sources. The first two keep Django's
// exact precedence (otel.py:calculate_cost_from_tokens): litellm table by
// exact model key, else per-org CustomAIModel. A provider-prefixed name that
// both miss ("openai/gpt-4o") is then priced from the table's bare entry when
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
// provider entry. A dashed catalogue version can price a dotted slug.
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
	// Exhaust the original spelling (including reseller-specific rates) before
	// retrying the catalogue. Never rewrite the model used for custom pricing.
	if c, ok := table.prefixedCost(model, promptTokens, completionTokens, viaOpenRouter, false); ok {
		return c, true
	}
	if dashed := dashedPriceModel(model); dashed != model {
		if c, ok := table.Cost(dashed, promptTokens, completionTokens); ok {
			return c, true
		}
		// Only this dotted-to-dashed retry unwraps a leading "openrouter/", so
		// the original spelling of an undotted name is priced as before.
		return table.prefixedCost(dashed, promptTokens, completionTokens, viaOpenRouter, true)
	}
	return 0, false
}

func (t *Table) prefixedCost(model string, prompt, completion int32, viaOpenRouter, unwrapOpenRouter bool) (float64, bool) {
	if viaOpenRouter {
		if c, ok := t.OpenRouterCost(model, prompt, completion); ok {
			return c, true
		}
	}
	if c, ok := t.ProviderPrefixedCost(model, prompt, completion); ok {
		return c, true
	}
	if slug, ok := strings.CutPrefix(model, openRouterPrefix); viaOpenRouter && unwrapOpenRouter && ok {
		return t.ProviderPrefixedCost(slug, prompt, completion)
	}
	return 0, false
}

var dottedPriceVersion = regexp.MustCompile(`(^|-)[0-9]+(\.[0-9]+)+(-|$)`)

// dashedPriceModel changes a numeric version segment, never a provider namespace.
func dashedPriceModel(model string) string {
	start := strings.LastIndexByte(model, '/') + 1
	name := model[start:]
	if !strings.Contains(name, ".") {
		return model
	}
	return model[:start] + dottedPriceVersion.ReplaceAllStringFunc(name, func(version string) string {
		return strings.ReplaceAll(version, ".", "-")
	})
}
