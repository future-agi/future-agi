package server

import (
	"context"
	"errors"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// resolveFallbackProvider resolves fallbackModel, a model fallback hop, to the
// provider and the model it is sent upstream as. routed is the routing
// override (a routing.targets model_override) that renamed it, "" when none
// did: the hop is judged on it too, and booked under it (OME-1057).
func (h *Handlers) resolveFallbackProvider(ctx context.Context, orgID string, orgCfg *tenant.OrgConfig, rc *models.RequestContext, fallbackModel string) (p providers.Provider, providerID, upstream, routed string, ok bool) {
	if rc.ProviderLocked && rc.LockedProvider != "" {
		return h.resolveLockedFallbackProvider(ctx, orgID, orgCfg, rc, fallbackModel, rc.LockedProvider)
	}
	// The org's own provider is sent the id it registered (orgModelFor), as
	// the primary is; the request's own metadata stays the primary's.
	orgProvider, orgProviderID, orgUpstream, _, buildErr := h.orgRouteFor(rc, orgID, orgCfg, fallbackModel)
	if orgProvider != nil {
		rc.Metadata["billing_mode"] = billingBYOK
		return orgProvider, orgProviderID, orgUpstream, "", true
	}
	noteUnbuiltHop(rc, orgCfg, orgProviderID, fallbackModel, buildErr)

	// A key limited to its org's providers falls back only to a managed
	// model, or to a global provider ID it holds its own credentials for —
	// decided per fallback, not from the primary's org_provider_* flags.
	// The credit pre-check ran for the primary; a managed fallback needs it
	// again, or an org with no credit is served once its own provider fails.
	if h.orgProvidersOnly(ctx, rc) {
		prevBilling := rc.Metadata["billing_mode"]
		delete(rc.Metadata, "managed_model")
		if h.managedCreditAvailable(orgID) {
			if p, upstream, ok := h.resolveManaged(rc, orgCfg, fallbackModel); ok {
				return p, p.ID(), upstream, "", true
			}
		}
		fbResult, err := h.registry.ResolveWithRouting(fallbackModel)
		if err != nil {
			return nil, "", fallbackModel, "", false
		}
		resolvedModel := fallbackModel
		if fbResult.ModelOverride != "" {
			resolvedModel = fbResult.ModelOverride
			if fbResult.Routed {
				routed = fbResult.ModelOverride
			}
		}
		p, err := h.providerForKey(ctx, rc, orgID, orgCfg, fbResult.Provider.ID(), fbResult.Provider, resolvedModel)
		if err != nil {
			return nil, "", fallbackModel, "", false
		}
		if rc.Metadata["billing_mode"] == billingManaged && !models.PlatformFunded(rc) && !models.BundleFunded(rc) && !h.managedCreditAvailable(orgID) {
			rc.Metadata["billing_mode"] = prevBilling
			return nil, "", fallbackModel, "", false
		}
		return p, fbResult.Provider.ID(), resolvedModel, routed, true
	}

	fbResult, fbErr := h.resolveRegistryModel(fallbackModel)
	if fbErr != nil {
		return nil, "", fallbackModel, "", false
	}
	fbProvider := fbResult.Provider
	if shouldApplyOrgProviderOverride(rc) {
		fbProvider = h.applyOrgProviderOverride(orgID, orgCfg, fbResult.Provider.ID(), fbResult.Provider)
	}
	resolvedModel := fallbackModel
	if fbResult.ModelOverride != "" {
		resolvedModel = fbResult.ModelOverride
		if fbResult.Routed {
			routed = fbResult.ModelOverride
		}
	}
	return fbProvider, fbResult.Provider.ID(), resolvedModel, routed, true
}

// resolveLockedFallbackProvider resolves a model-fallback hop when the request
// is locked to lockTarget: another model served by lockTarget is allowed, while
// any model that would leave lockTarget for another provider is refused.
func (h *Handlers) resolveLockedFallbackProvider(ctx context.Context, orgID string, orgCfg *tenant.OrgConfig, rc *models.RequestContext, fallbackModel, lockTarget string) (providers.Provider, string, string, string, bool) {
	modelOnLocked := fallbackModel
	if prefix, rest, hasSlash := strings.Cut(fallbackModel, "/"); hasSlash && rest != "" {
		if prefix == lockTarget {
			modelOnLocked = rest
		} else {
			_, isGlobalOther := h.registry.GetProvider(prefix)
			isOrgOther := orgCfg != nil && orgCfg.Providers != nil && orgCfg.Providers[prefix] != nil
			if isGlobalOther || isOrgOther {
				return nil, "", fallbackModel, "", false
			}
		}
	}

	// Org provider check strictly for lockTarget.
	if orgCfg != nil && h.orgProviderCache != nil {
		if pcfg := orgCfg.Providers[lockTarget]; pcfg != nil && pcfg.Enabled {
			if host, listed := orgProviderListing(pcfg, lockTarget, fallbackModel); listed {
				p, err := h.orgProviderCache.GetOrCreateWithTenantConfig(orgID, lockTarget, pcfg.APIKey, pcfg)
				if err == nil && p != nil {
					rc.Metadata["billing_mode"] = billingBYOK
					return p, lockTarget, orgModelFor(p, fallbackModel, host), "", true
				}
				noteUnbuiltHop(rc, orgCfg, lockTarget, fallbackModel, err)
			}
		}
	}

	// Customer keys bound strictly to org providers can only fall back on a
	// managed locked provider or an org-credentialed locked provider.
	globalP, hasGlobal := h.registry.GetProvider(lockTarget)
	if !hasGlobal {
		return nil, "", fallbackModel, "", false
	}
	if h.orgProvidersOnly(ctx, rc) {
		if h.managedCreditAvailable(orgID) {
			if p, upstream, ok := h.resolveManaged(rc, orgCfg, fallbackModel); ok && p.ID() == lockTarget {
				return p, lockTarget, upstream, "", true
			}
		}
		if !h.registry.KnowsModel(lockTarget, modelOnLocked, h.catalogueKnows) && !h.registry.KnowsModel(lockTarget, fallbackModel, h.catalogueKnows) {
			return nil, "", fallbackModel, "", false
		}
		prevBilling := rc.Metadata["billing_mode"]
		p, err := h.providerForKey(ctx, rc, orgID, orgCfg, lockTarget, globalP, modelOnLocked)
		if err != nil {
			return nil, "", fallbackModel, "", false
		}
		if rc.Metadata["billing_mode"] == billingManaged && !models.PlatformFunded(rc) && !models.BundleFunded(rc) && !h.managedCreditAvailable(orgID) {
			rc.Metadata["billing_mode"] = prevBilling
			return nil, "", fallbackModel, "", false
		}
		return p, lockTarget, modelOnLocked, "", true
	}

	// Global/internal keys: lockTarget must serve the fallback model.
	resolved := modelOnLocked
	if !h.registry.KnowsModel(lockTarget, resolved, h.catalogueKnows) {
		if fallbackModel != resolved && h.registry.KnowsModel(lockTarget, fallbackModel, h.catalogueKnows) {
			resolved = fallbackModel
		} else {
			return nil, "", fallbackModel, "", false
		}
	}
	p, err := h.providerForKey(ctx, rc, orgID, orgCfg, lockTarget, globalP, resolved)
	if err != nil {
		return nil, "", fallbackModel, "", false
	}
	return p, lockTarget, resolved, "", true
}

// useProviderFailover reports whether a request fails over across the global
// providers that serve its model. Only a key that may use any global provider
// does: failover picks among config.yaml providers, so a customer key would
// otherwise reach upstreams it holds no credentials for.
func (h *Handlers) useProviderFailover(ctx context.Context, fo *routing.Failover, rc *models.RequestContext) bool {
	return fo != nil && fo.IsEnabled() && h.registry.Router() != nil &&
		h.registry.Router().HasTargets(rc.Model) && !h.orgProvidersOnly(ctx, rc)
}

// shouldTryModelFallback reports whether err moves the request down its model
// fallback chain. An auto-routed request falls back on provider-side failures
// (including auth, billing, missing/invalid model, 429, 5xx, timeout, and open
// circuit) even when the org configured no failover or a narrower status list:
// its runners-up are part of the auto decision. A run that no target had budget
// room for is judged as a 429 (noRoomAs429), as a fallback model may cost less,
// unless the org turned its fallbacks off.
func shouldTryModelFallback(fo *routing.Failover, rc *models.RequestContext, orgCfg *tenant.OrgConfig, err error) bool {
	if isGatewayToolRequestError(err) {
		return false
	}
	if trigger, decided := requestFallbackDecision(rc, orgCfg, err); decided {
		return trigger
	}
	if routing.LacksTool(err) {
		return true
	}
	if noBudgetRoom(rc, err) && !requestFallbacksEnabled(orgCfg) {
		return false
	}
	err = noRoomAs429(rc, err)
	if requestFallbackErr(rc, orgCfg, err) { // the request's own models[]
		return true
	}
	if rc.Metadata["auto_model"] != "" && routing.ShouldAutoFallback(err) {
		return true
	}
	if fo != nil {
		return fo.ShouldFailover(err)
	}
	return routing.IsCircuitOpen(err) || errors.Is(err, routing.ErrCircuitOpen)
}

// admitFallbackHop reports whether the request may move on to model on
// providerID after an attempt failed (call-order step 14): the hop must be
// allowed, then take its own hold. A hop it refuses is not dispatched.
func (h *Handlers) admitFallbackHop(rc *models.RequestContext, orgCfg *tenant.OrgConfig, providerID, model string, selected ...providers.Provider) bool {
	if h.enforceOSSFailoverIsolation(rc, providerID, model) != nil {
		return false
	}
	// Bundle-funded requests (OSS or all_models_bundle) are strictly pinned to
	// the model admitted and priced by bundle admission; never permit a fallback
	// hop to switch to another model (higher-cost or non-bundle) at the admitted
	// model's rate while skipping the wallet.
	if models.BundleFunded(rc) {
		if admitted := rc.Metadata[metaBundleModel]; admitted != "" {
			if spec, ok := catalog.ClassifyBundleModel(model); !ok || spec.CanonicalID != admitted {
				return false
			}
		}
	}
	if !h.fallbackHopAllowed(rc, orgCfg, providerID, model, selected...) {
		return false
	}
	ok, err := h.reserveAdd(rc, providerID, model)
	return ok && err == nil
}

// providerAllowedByLock compares canonical routing IDs, not org adapter IDs.
func providerAllowedByLock(rc *models.RequestContext, id string) bool {
	if rc.ProviderLocked && rc.LockedProvider != "" {
		return id == rc.LockedProvider
	}
	return rc.Metadata["provider_locked"] != "true" ||
		(rc.Metadata["provider_lock_target"] != "" && id == rc.Metadata["provider_lock_target"])
}

func (h *Handlers) resolveFallbackProviderExcluding(ctx context.Context, orgID string, orgCfg *tenant.OrgConfig, rc *models.RequestContext, model string, excluded map[string]bool) (providers.Provider, string, string, bool) {
	noted := len(rc.UnbuiltHops)
	p, id, upstream, _, ok := h.resolveFallbackProviderWithExclusion(ctx, orgID, orgCfg, rc, model, excluded)
	rc.UnbuiltHops = rc.UnbuiltHops[:noted] // no hop of the chain that the record is of
	return p, id, upstream, ok
}

// resolveFallbackProviderWithExclusion is resolveFallbackProvider without the providers
// that excluded names. A provider of the org that could not be set up for model is noted
// for the record (rc.UnbuiltHops) when no other serves it.
func (h *Handlers) resolveFallbackProviderWithExclusion(ctx context.Context, orgID string, orgCfg *tenant.OrgConfig, rc *models.RequestContext, model string, excluded map[string]bool) (_ providers.Provider, _, _, _ string, ok bool) {
	if ctx.Err() != nil {
		return nil, "", model, "", false
	}
	noted := len(rc.UnbuiltHops)
	defer func() {
		if ok {
			rc.UnbuiltHops = rc.UnbuiltHops[:noted]
		}
	}()
	if len(excluded) > 0 {
		if !(rc.ProviderLocked && rc.LockedProvider != "") {
			orgProvider, orgProviderID, upstream, _, buildErr := h.orgRouteForExcluding(rc, orgID, orgCfg, model, excluded)
			if orgProvider != nil && providerAllowedByLock(rc, orgProviderID) {
				rc.Metadata["billing_mode"] = billingBYOK
				return orgProvider, orgProviderID, upstream, "", true
			}
			noteUnbuiltHop(rc, orgCfg, orgProviderID, model, buildErr)
		}
		if !h.orgProvidersOnly(ctx, rc) {
			overrides := h.targetOverrides(ctx, rc, orgID, orgCfg)
			result, err := h.registry.ResolveForScope(model, excluded, overrides.healthException())
			if err != nil || !providerAllowedByLock(rc, result.Provider.ID()) {
				return nil, "", model, "", false
			}
			p := overrides.apply(result.Provider.ID(), result.Provider)
			if p == result.Provider && h.configuredProvidersBarred(ctx, rc) {
				return nil, "", model, "", false
			}
			upstream, routed := model, ""
			if result.ModelOverride != "" {
				upstream = result.ModelOverride
				if result.Routed {
					routed = result.ModelOverride
				}
			}
			return p, result.Provider.ID(), upstream, routed, true
		}
	}
	p, id, upstream, routed, ok := h.resolveFallbackProvider(ctx, orgID, orgCfg, rc, model)
	if !ok || p == nil || excluded[id] || !providerAllowedByLock(rc, id) {
		return nil, "", model, "", false
	}
	return p, id, upstream, routed, true
}
