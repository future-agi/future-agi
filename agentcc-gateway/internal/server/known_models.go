package server

import (
	"errors"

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

// resolveRegistryModelExcluding is resolveRegistryModel excluding the named
// providers while preserving ResolveKnownWithRouting's catalogue-only rule
// when the gateway enforces API keys.
func (h *Handlers) resolveRegistryModelExcluding(model string, excluded map[string]bool) (*providers.ResolveResult, error) {
	if len(excluded) == 0 {
		return h.resolveRegistryModel(model)
	}
	if h.keyStore == nil {
		return h.registry.ResolveForScope(model, excluded, nil)
	}
	return h.registry.ResolveKnownForScope(model, excluded, nil, h.catalogueKnows)
}

// resolveAllowedRegistryModel is resolveRegistryModelPreferred, with rc's
// sticky provider, among the providers of model that the org's rules and the
// key's own provider list allow. The refused ones leave before the routing
// strategy runs, so the others keep their turns and their weights. When every
// provider is refused, or the one the caller named ("<provider>/<model>"), or
// when no allowed one serves model, nothing leaves: the caller's own check then
// refuses the call with the rule as the reason.
func (h *Handlers) resolveAllowedRegistryModel(rc *models.RequestContext, orgCfg *tenant.OrgConfig, model string) (*providers.ResolveResult, error) {
	sticky := h.stickyPromptCacheProvider(rc, model)
	if rc.Metadata[metaKeyAllowedProviders] == "" && !orgCfg.RestrictsProviders() {
		return h.resolveRegistryModelPreferred(model, sticky)
	}
	refused, allowed := map[string]bool{}, false
	judge := func(id string) error {
		p, ok := h.registry.GetProvider(id)
		if !ok {
			return nil
		}
		if passedOver(h.choiceRefusal(rc, orgCfg, id, model, p), model, id) {
			refused[id] = true
		} else {
			allowed = true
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
	if errors.Is(err, providers.ErrOnlyExcludedServe) {
		// An allowed one is configured and cannot serve model under its name.
		return h.resolveRegistryModelPreferred(model, sticky)
	}
	return result, err
}

// choiceRefusal is what keeps the gateway's provider id out of the choice of a
// provider for model (passedOver): the org's rules, then the key's own provider
// list.
func (h *Handlers) choiceRefusal(rc *models.RequestContext, orgCfg *tenant.OrgConfig, id, model string, p providers.Provider) *models.APIError {
	if refusal := h.orgPolicyRefusal(rc, orgCfg, id, model, p); refusal != nil {
		return refusal
	}
	if !providerAllowedByCSV(rc.Metadata[metaKeyAllowedProviders], id) {
		return errKeyProviderDenied(id)
	}
	return nil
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
