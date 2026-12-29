package server

import (
	"cmp"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/billing/mediabound"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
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

// noteTarget records whose own API the next attempt goes to, and what is sent there.
func (h *Handlers) noteTarget(rc *models.RequestContext, selected ...providers.Provider) {
	h.tellsTools(rc)
	b := &rc.Billing
	b.OutputLimitVendor, b.SendsTool, b.ToOpenRouter, b.ToPerplexity = "", nil, false, false
	if len(selected) == 0 {
		return
	}
	b.OutputLimitVendor, b.ToOpenRouter = providers.OutputLimitVendor(selected[0]), h.openRouterTarget(rc, selected[0])
	if p, ok := selected[0].(interface{ BaseURLHost() string }); ok {
		b.ToPerplexity = p.BaseURLHost() == "api.perplexity.ai"
	}
	switch selected[0].(type) {
	case *anthropic.Provider:
		b.SendsTool = func(string) bool { return true }
	case *gemini.Provider:
		b.SendsTool = models.IsBuiltinCapability
	case *bedrock.Provider, *cohere.Provider:
		b.SendsTool = func(string) bool { return false }
	}
}

// ModelFacts is what the gateway knows about model on providerID, for the most
// that rc's next attempt can cost.
func (h *Handlers) ModelFacts(rc *models.RequestContext, providerID, model string) agentbudget.ModelFacts {
	if credentialType(rc) == models.CredentialManaged {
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
	vendor := rc.Billing.OutputLimitVendor
	facts := agentbudget.ModelFacts{ID: cmp.Or(vendor, "other") + "/" + model, KeepsLimit: vendor != "", RefusesLongPrompts: vendor != "",
		NoFiles: rc.Billing.ToOpenRouter && h.openRouterNoFiles(model), Search: mediabound.SearchOf(model)}
	if rc.Billing.ToPerplexity && facts.Search.Requests == 0 {
		facts.Search = mediabound.SearchOf("perplexity/" + model)
	}
	if db := h.ModelDB(); db != nil {
		in, out, ok := db.GetLimits(providerID + "/" + model)
		if !ok {
			in, out, _ = db.GetLimits(model)
		}
		facts.Context, facts.MaxOutput = in, out
	}
	return facts
}

// openRouterNoFiles is ManagedNoFiles for an own key at OpenRouter. It is false when
// this gateway does not have OpenRouter's catalog.
func (h *Handlers) openRouterNoFiles(model string) bool {
	for _, mp := range h.registry.ManagedProviders() {
		if mp.Type == openRouterType && h.ManagedNoFiles(mp.ID, model) {
			return true
		}
	}
	return false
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
