package server

import (
	"cmp"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/billing/mediabound"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
)

// capAttempt keeps rc's next attempt under the call's maximum
// (agentbudget CapAttempt), or returns the refusal of the attempt.
func (h *Handlers) capAttempt(rc *models.RequestContext, kind models.AttemptKind, providerID, model string) *models.APIError {
	if rc.Billing.Maximum == nil {
		return nil
	}
	rb, _ := runBudgets.Load(h)
	capper, ok := rb.(interface {
		CapAttempt(rc *models.RequestContext, kind models.AttemptKind, providerID, model string) *models.APIError
	})
	if !ok {
		return nil // no run budget set the maximum
	}
	return capper.CapAttempt(rc, kind, providerID, cmp.Or(model, rc.Model))
}

// ModelFacts is what the gateway knows about model on providerID, for the most
// that rc's next attempt on credits can cost.
func (h *Handlers) ModelFacts(rc *models.RequestContext, providerID, model string) agentbudget.ModelFacts {
	b := &rc.Billing
	facts := agentbudget.ModelFacts{ID: model, RefusesLongPrompts: true,
		NoFiles: h.ManagedNoFiles(providerID, model), Search: mediabound.SearchOf(model),
		Context: b.EndpointContext, MaxOutput: b.EndpointMaxOutput, KeepsLimit: h.limitIsSure(providerID, model)}
	if m, ok := h.catalog.Load().Get(providerID, model); ok {
		facts.Context, facts.MaxOutput = max(facts.Context, m.ContextLength), max(facts.MaxOutput, m.MaxOutputTokens)
	}
	if facts.MaxOutput == 0 {
		facts.MaxOutput = facts.Context
	}
	return facts
}

// limitIsSure reports whether an answer of a credits model ends at the output
// limit that is sent. It is the one place for that: the maximum price of a call
// counts the model's longest answer for every other model. Not sure are a model
// that does not list the parameter, one that reasons (OpenRouter says only for most
// providers that the limit covers it), and four that reason or search without listing it.
func (h *Handlers) limitIsSure(providerID, model string) bool {
	m, ok := h.catalog.Load().Get(providerID, model)
	if !ok || strings.HasPrefix(m.ID, "anthropic/") || m.Supports("reasoning") || m.Supports("include_reasoning") {
		return false
	}
	switch id, _, _ := strings.Cut(m.ID, ":"); id {
	case "openai/gpt-5.2-chat", "openai/gpt-chat-latest", "perplexity/sonar", "perplexity/sonar-pro": // calendar:allow models that do not say it, not models to call
		return false
	}
	return m.Supports("max_tokens") || m.Supports("max_completion_tokens")
}
