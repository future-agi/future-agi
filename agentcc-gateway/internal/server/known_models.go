package server

import (
	"fmt"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The gateway's own registry, for the requests not limited to their org's
// providers (internal keys and licence-authorized requests): on a gateway
// with keys they are served only catalogue or configured models.

// resolveRegistryModel resolves model in the gateway's registry. With keys,
// a "<provider>/<model>" match or the only configured provider serves only a
// model that provider lists or the catalogue has for it
// (Registry.ResolveKnownWithRouting); router targets and model_map are
// unchanged. Without keys it is Registry.ResolveWithRouting.
func (h *Handlers) resolveRegistryModel(model string) (*providers.ResolveResult, error) {
	return h.resolveRegistryModelPreferred(model, "")
}

// resolveRegistryModelPreferred is resolveRegistryModel with a sticky
// preferred provider (e.g. from prompt_cache_key affinity).
func (h *Handlers) resolveRegistryModelPreferred(model, preferredProvider string) (*providers.ResolveResult, error) {
	if h.keyStore == nil {
		if preferredProvider != "" {
			return h.registry.ResolveWithPreferredProvider(model, preferredProvider)
		}
		return h.registry.ResolveWithRouting(model)
	}
	if preferredProvider != "" {
		return h.registry.ResolveKnownWithPreferredProvider(model, preferredProvider, h.catalogueKnows)
	}
	return h.registry.ResolveKnownWithRouting(model, h.catalogueKnows)
}

// resolveRegistryModelExcluding is resolveRegistryModel without the excluded
// providers, for a model that another provider lists or that has a routing
// target on one: a target serves it, else the provider model_map names, else
// the first other one that lists it. Each of these is configured, so the
// catalogue rule of resolveRegistryModel holds without a look at the catalogue.
func (h *Handlers) resolveRegistryModelExcluding(model string, excluded map[string]bool) (*providers.ResolveResult, error) {
	result, err := h.registry.ResolveForScope(model, excluded, nil)
	if err == nil {
		return result, nil
	}
	for _, id := range h.registry.ProvidersFor(model) {
		if p, ok := h.registry.GetProvider(id); ok && !excluded[id] {
			return &providers.ResolveResult{Provider: p}, nil
		}
	}
	return nil, err
}

// resolveAllowedRegistryModel is resolveRegistryModelPreferred, with rc's
// sticky provider, among the providers of model that the org's rules allow.
// The refused ones leave before the routing strategy runs, so the others keep
// their turns and their weights. When the rules refuse every provider, or the
// one the caller named ("<provider>/<model>"), nothing leaves: the caller's own
// check then refuses the call with the rule as the reason.
func (h *Handlers) resolveAllowedRegistryModel(rc *models.RequestContext, orgCfg *tenant.OrgConfig, model string) (*providers.ResolveResult, error) {
	sticky := h.stickyPromptCacheProvider(rc, model)
	if !orgCfg.RestrictsProviders() {
		return h.resolveRegistryModelPreferred(model, sticky)
	}
	refused, allowed := map[string]bool{}, false
	judge := func(id string) error {
		if p, ok := h.registry.GetProvider(id); ok && passedOver(h.orgPolicyRefusal(rc, orgCfg, id, model, p), model, id) {
			refused[id] = true
		} else {
			allowed = allowed || ok
		}
		return nil
	}
	_, _ = h.registry.ExcludeTargets(model, judge)
	for _, id := range h.registry.ProvidersFor(model) {
		_ = judge(id)
	}
	if len(refused) == 0 || !allowed {
		return h.resolveRegistryModelPreferred(model, sticky)
	}
	if sticky != "" && !refused[sticky] {
		if result, err := h.resolveRegistryModelPreferred(model, sticky); err == nil && !refused[result.Provider.ID()] {
			return result, nil
		}
	}
	result, err := h.resolveRegistryModelExcluding(model, refused)
	if err == nil {
		return result, nil
	}
	// No allowed provider lists the model and no allowed target took the call.
	// When one of these targets is only down for now, the answer is a 503. When
	// each of them sends the model under another name, the router picks none for
	// a listed model, and the answer is the rule, as when the rules refuse every
	// provider.
	targets, _ := h.registry.UnrestrictedResolution(model, func(string) bool { return true })
	for _, id := range targets {
		if !refused[id] {
			return nil, models.ErrServiceUnavailable(fmt.Sprintf("all providers for model %q are unavailable", model))
		}
	}
	return h.resolveRegistryModel(model)
}

// resolveRegistryProvider is resolveRegistryModel's provider.
func (h *Handlers) resolveRegistryProvider(model string) (providers.Provider, error) {
	result, err := h.resolveRegistryModel(model)
	if err != nil {
		return nil, err
	}
	return result.Provider, nil
}

// catalogueKnows reports whether the gateway's catalogue has model for
// providerID (catalogHas: listed and priced); false with no catalogue.
func (h *Handlers) catalogueKnows(providerID, model string) bool {
	return h.catalog != nil && h.catalogHas(providerID, model)
}

// resolve is the realtime handler's resolveRegistryProvider.
func (rh *RealtimeHandler) resolve(model string) (providers.Provider, error) {
	var (
		result *providers.ResolveResult
		err    error
	)
	if rh.keyStore == nil {
		result, err = rh.registry.ResolveWithRouting(model)
	} else {
		result, err = rh.registry.ResolveKnownWithRouting(model, rh.known)
	}
	if err != nil {
		return nil, err
	}
	return result.Provider, nil
}
