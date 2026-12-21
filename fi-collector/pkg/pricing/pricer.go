package pricing

import (
	"context"
	"regexp"
	"strings"
	"sync/atomic"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/pricingname"
)

// Only the separator within Claude's major.minor version is interchangeable.
// Keep provider paths, Bedrock namespaces and release suffixes intact.
var dottedClaudeVersion = regexp.MustCompile(`^((?:.*/)?(?:(?:[a-z0-9-]+\.)?anthropic\.)?claude-(?:(?:opus|sonnet|haiku|fable|mythos)-)?[0-9]+)\.([0-9]+(?:[-.:@][^/]*)?)$`)

// dashedClaudeVersion is the reverse, for a key the catalogue lists only with
// the dot. A one- or two-digit minor keeps a dated release
// ("claude-sonnet-4-20250514") from reading as a version.
var dashedClaudeVersion = regexp.MustCompile(`^((?:.*/)?(?:(?:[a-z0-9-]+\.)?anthropic\.)?claude-(?:(?:opus|sonnet|haiku|fable|mythos)-)?[0-9]+)-([0-9]{1,2}(?:[-.:@][^/]*)?)$`)

// claudeAlias is model with the other separator in its Claude major.minor
// version, or "" when model names none. fromDotted reports that the alias is
// the dashed spelling of a dotted name.
func claudeAlias(model string) (alias string, fromDotted bool) {
	if !strings.Contains(model, "claude-") {
		return "", false
	}
	if alias = dottedClaudeVersion.ReplaceAllString(model, "${1}-${2}"); alias != model {
		return alias, true
	}
	if alias = dashedClaudeVersion.ReplaceAllString(model, "${1}.${2}"); alias != model {
		return alias, false
	}
	return "", false
}

// Pricer tries the org's exact price, exact catalog keys (including the router
// slug for OpenRouter traffic), then provider-checked and Claude aliases.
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
// org's own price and the exact table key miss, OpenRouter's rate for the
// slug (the table's "openrouter/<slug>" entry) is tried before direct-provider
// fallbacks.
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
	at := pricedAt(ctx)
	alias, fromDotted := claudeAlias(model)
	if p.custom != nil && orgID != "" {
		// Read only the authenticated workspace's view of the org's prices;
		// without one, the catalogue prices the span.
		workspaceID := ""
		if resolved := auth.FromContext(ctx); resolved != nil {
			workspaceID = resolved.WorkspaceID
		}
		// Use the resolved project, not the sender's project_type hint. Unknown
		// and non-Observe projects keep their existing custom estimate, except
		// where the price overrides a catalogue key for the name: that is
		// configured per million too.
		types, _ := ctx.Value(projectTypesKey{}).(map[string]string)
		_, catalogued := table.Cost(model, promptTokens, completionTokens)
		if !catalogued && fromDotted {
			_, catalogued = table.Cost(alias, promptTokens, completionTokens)
		}
		if !catalogued {
			_, catalogued = table.ProviderPrefixedCostAt(model, promptTokens, completionTokens, at)
		}
		if !catalogued && fromDotted {
			_, catalogued = table.ProviderPrefixedCostAt(alias, promptTokens, completionTokens, at)
		}
		perMillion := catalogued || types[projectID] == auth.ProjectTypeObserve
		lookupCtx := ctx
		if pricingname.SavedNamesFrom(ctx).Redacts(projectID) {
			// The name may be the one sent before the scrub: never log it.
			lookupCtx = withHiddenModelName(ctx)
		}
		// An org's own price for the exact name beats the prefix fallbacks.
		if c, ok := p.custom.Cost(lookupCtx, orgID, workspaceID, model, promptTokens, completionTokens, perMillion); ok {
			return c, true
		}
	}
	if c, ok := table.CostAt(model, promptTokens, completionTokens, at); ok {
		return c, true
	}
	if viaOpenRouter {
		if c, ok := table.OpenRouterCostAt(model, promptTokens, completionTokens, at); ok {
			return c, true
		}
	}
	if c, ok := table.ProviderPrefixedCostAt(model, promptTokens, completionTokens, at); ok {
		return c, true
	}
	if alias == "" {
		return 0, false
	}
	if c, ok := table.CostAt(alias, promptTokens, completionTokens, at); ok {
		return c, true
	}
	// A dotted alias is an exact key only. The dashed spelling of a dotted
	// name retries the router and provider-checked lookups in the same order.
	if !fromDotted {
		return 0, false
	}
	if viaOpenRouter {
		if c, ok := table.OpenRouterCostAt(alias, promptTokens, completionTokens, at); ok {
			return c, true
		}
	}
	return table.ProviderPrefixedCostAt(alias, promptTokens, completionTokens, at)
}
