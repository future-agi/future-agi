package server

import (
	"context"
	"errors"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// publicProviderLabel hides internal managed vendor identifiers in user-facing
// headers and error messages while leaving BYOK and non-internal provider names
// untouched.
func publicProviderLabel(rc *models.RequestContext, providerID string) string {
	if rc != nil && rc.Metadata["billing_mode"] == billingManaged && strings.Contains(strings.ToLower(providerID), "vercel") {
		return "future_agi"
	}
	return providerID
}

// orgHasCredentials reports whether the org holds its own credentials for a
// provider ID, which applyOrgProviderOverride then uses in place of the
// global provider's.
func orgHasCredentials(orgCfg *tenant.OrgConfig, providerID string) bool {
	if orgCfg == nil {
		return false
	}
	pc := orgCfg.Providers[providerID]
	return pc != nil && pc.Enabled && pc.HasCredentials()
}

// providerForKey returns the instance of the global provider providerID that
// rc's key may call for model (the id sent upstream), and records how it is
// paid for. A key limited to its org's providers gets the org's own build of
// it when the org holds credentials for that ID — refused if it cannot be
// built, never the global instance in its place — or, failing that, the
// global instance only when the provider is managed, the org has opted in,
// and the managed call can be billed (managedServes). Any other key may use
// the global instance; the caller applies its usual org override.
func (h *Handlers) providerForKey(ctx context.Context, rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, providerID string, global providers.Provider, model string) (providers.Provider, error) {
	if !h.orgProvidersOnly(ctx, rc) {
		return global, nil
	}
	if orgHasCredentials(orgCfg, providerID) && h.orgProviderCache != nil {
		pc := orgCfg.Providers[providerID]
		p, err := h.orgProviderCache.GetOrCreateWithTenantConfig(orgID, providerID, pc.APIKey, pc, rc.Flags.AdmissionDryRun != nil)
		if err != nil {
			return nil, orgProviderError(rc.Model, providerID, err)
		}
		rc.Metadata["billing_mode"] = billingBYOK
		return p, nil
	}
	if orgCfg.ManagedModelsEnabled() && h.registry.IsManaged(providerID) && managedEndpoint(rc) && !onOrgKeyOnly(rc) && h.managedServesFor(rc, providerID, model) {
		rc.Metadata["billing_mode"] = billingManaged
		return global, nil
	}
	if orgCfg.ManagedModelsEnabled() && h.registry.IsManaged(providerID) && managedEndpoint(rc) {
		if err := h.routerCreditError(providerID, model, "provider", providerID); err != nil {
			return nil, err
		}
	}
	if h.catalog == nil && global != nil && rc.Metadata["key_type"] == "managed" && !h.registry.IsManaged(providerID) &&
		(rc.ProviderLocked || rc.Metadata["provider_locked"] == "true" || rc.Metadata["provider_lock_target"] == providerID) {
		return global, nil
	}
	return nil, errProviderNotPermitted
}

// onOrgKeyOnly reports whether rc is a run that the platform sends with its own
// key for the org because the org has a provider key for it (an evaluation, a
// prompt run). Such a run is never billed to Future AGI credits: when none of
// the org's providers here serves the model, the platform sends the run to the
// org's provider itself.
func onOrgKeyOnly(rc *models.RequestContext) bool {
	return rc.Metadata[platformByokMetadata] == "true"
}

// resolveManaged sends model to a managed provider when the org has opted in
// and one serves it. A name no managed provider takes as it is is tried as
// the catalogue id it names (managedCatalogID: "gpt-4o" for
// "openai/gpt-4o"). It points rc.Request at the model ID the provider takes.
// A platform run never goes to one (onOrgKeyOnly).
func (h *Handlers) resolveManaged(rc *models.RequestContext, orgCfg *tenant.OrgConfig, model string) (providers.Provider, string, bool) {
	if !orgCfg.ManagedModelsEnabled() || !managedEndpoint(rc) || onOrgKeyOnly(rc) {
		return nil, "", false
	}
	p, upstream, ok := h.registry.ResolveManaged(model, h.catalogHas)
	if !ok {
		if id, _ := h.managedCatalogID(model); id != "" {
			p, upstream, ok = h.registry.ResolveManaged(id, h.catalogHas)
		}
	}
	if !ok || !h.managedServesFor(rc, p.ID(), upstream) {
		return nil, "", false
	}
	rc.Provider = p.ID()
	rc.Metadata["billing_mode"] = billingManaged
	if upstream != model {
		rc.Metadata["managed_model"] = upstream
		if rc.Request != nil {
			rc.Request.Model = upstream
		}
	}
	return p, upstream, true
}

// resolveOnOrgKeyUnderManagedID sends model, which no managed provider
// serves on Future AGI's key (resolveManaged), to the org's own key when the
// managed resolver names a provider the org holds its own credentials for
// and that provider's upstream routes ids its catalogue does not list
// (catalog.RoutesUnlisted): "<managed id>/<model>" with a model the
// catalogue does not list, or a model it lists with no fixed price (a router
// such as openrouter/auto), by its id or behind that prefix. The call is
// built from the org's own credentials and refused if they cannot be built
// (providerForKey), so it is the org's own call (byok) and is never billed
// to Future AGI credits. ok is false when this does not apply; err is the
// refusal when it does.
func (h *Handlers) resolveOnOrgKeyUnderManagedID(ctx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, model string) (p providers.Provider, upstream string, ok bool, err error) {
	if !orgCfg.ManagedModelsEnabled() || !managedEndpoint(rc) || h.orgProviderCache == nil {
		return nil, "", false, nil
	}
	// Price availability does not change the identity of a listed BYOK call.
	cat := h.catalog.Load()
	global, upstream, found := h.registry.ResolveManaged(model, func(providerID, id string) bool {
		_, listed := cat.Get(providerID, id)
		return listed
	})
	if !found || !orgHasCredentials(orgCfg, global.ID()) || !h.catalog.Load().RoutesUnlisted(global.ID()) {
		return nil, "", false, nil
	}
	p, err = h.providerForKey(ctx, rc, rc.Metadata[tenant.MetadataKeyOrgID], orgCfg, global.ID(), global, upstream)
	if err != nil {
		return nil, "", true, err
	}
	rc.Provider = global.ID()
	if rc.Request != nil {
		rc.Request.Model = upstream
	}
	return p, upstream, true, nil
}

// managedServes reports whether a managed call of model, the id sent
// upstream, on providerID is served on Future AGI's key
// (catalog.ServesManaged): a provider serves only what its catalog lists at
// a supported current price, whatever the source and whichever path named it:
// the catalog, a configured model, a "<managed id>/<model>" prefix,
// a provider lock or a fallback.
func (h *Handlers) managedServes(providerID, model string) bool {
	return h.catalog.Load().ServesManaged(providerID, model)
}

func modelMatchesEndpointMode(m *catalog.Model, endpoint string) bool {
	if m == nil {
		return false
	}
	mode := m.EffectiveMode()
	switch endpoint {
	case "embedding":
		return mode == modeldb.ModeEmbedding
	case "image":
		return mode == modeldb.ModeImageGeneration
	case "speech", "speech_stream":
		return mode == modeldb.ModeAudioSpeech
	case "transcription", "translation":
		return mode == modeldb.ModeAudioTranscription
	case "rerank":
		return mode == modeldb.ModeRerank
	case "responses":
		return mode == "" || mode == modeldb.ModeChat || mode == "responses"
	default:
		return true
	}
}

// managedServesFor applies managedServes plus endpoint-specific modality and
// price card validation so non-chat endpoints only admit models matching that
// modality whose price representation can reserve and settle the call (e.g.
// rejecting chat models on /v1/embeddings or per-image-token listings on
// /v1/images/generations).
func (h *Handlers) managedServesFor(rc *models.RequestContext, providerID, model string) bool {
	cat := h.catalog.Load()
	if !cat.ServesManaged(providerID, model) {
		return false
	}
	if rc == nil {
		return true
	}
	switch rc.EndpointType {
	case "", "chat", "anthropic_messages", "decision", "video":
		return true
	case "responses":
		m, ok := cat.Get(providerID, model)
		return ok && modelMatchesEndpointMode(m, rc.EndpointType)
	default:
		m, hasModel := cat.Get(providerID, model)
		if !hasModel || !modelMatchesEndpointMode(m, rc.EndpointType) {
			return false
		}
		card, ok := cat.PriceCard(providerID, model, "")
		return ok && card.BillableForEndpoint(rc.EndpointType)
	}
}

// managedCreditAvailable reports whether the org may take a managed request
// it was not pre-checked for (a fallback): the credits plugin checked the
// balance only for the provider resolved before the pipeline ran.
func (h *Handlers) managedCreditAvailable(orgID string) bool {
	if h.orgLedger == nil || !h.requireManagedCredits || orgID == "" {
		return true
	}
	return h.orgLedger.BalanceMicros(orgID) > 0
}

// autoManagedProvider sends an auto-chosen managed-catalog model to the
// managed provider it was scored on, rather than letting name resolution
// read its "vendor/" prefix as a provider ID.
func (h *Handlers) autoManagedProvider(ctx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, d *routing.AutoDecision) (providers.Provider, bool) {
	if d == nil || !managedEndpoint(rc) || !h.registry.IsManaged(d.ProviderID) || !h.catalogHas(d.ProviderID, d.Model) {
		return nil, false
	}
	global, ok := h.registry.GetProvider(d.ProviderID)
	if !ok {
		return nil, false
	}
	p, err := h.providerForKey(ctx, rc, rc.Metadata["org_id"], orgCfg, d.ProviderID, global, d.Model)
	if err != nil {
		return nil, false
	}
	rc.Provider = d.ProviderID
	return p, true
}

// resolveNonChatProvider resolves a provider for non-chat endpoints
// (embeddings, images, audio, rerank, and the post-org/pool fallback in
// /v1/responses) while preserving three invariants:
//   - Internal/operator keys skip org provider overrides and use the global
//     operator provider when available (falling back to resolveOrgProvider
//     only if the global registry does not serve the model).
//   - Non-chat routes never apply chat-only org.ModelMap aliases
//     (host == "" && upstream != model).
//   - Customer keys (orgProvidersOnly) check the org's own BYOK providers
//     first (preserving org build errors and key provider ACL denials) before
//     connected account pools and managed-credit fallback.
func (h *Handlers) resolveNonChatProvider(ctx context.Context, rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, model string, tryPool bool) (providers.Provider, string, error) {
	var resting *models.APIError
	var deniedCount int
	var firstDeniedID string
	if h.orgProvidersOnly(ctx, rc) && orgID != "" {
		allowedCSV := ""
		if rc != nil && rc.Metadata != nil {
			allowedCSV = rc.Metadata[metaKeyAllowedProviders]
		}
		if orgCfg != nil && h.orgProviderCache != nil {
			p, providerID, upstream, host, dCount, dID, err := h.orgRouteForFiltered(rc, orgID, orgCfg, model, nil, allowedCSV, rc.Flags.AdmissionDryRun != nil)
			deniedCount, firstDeniedID = dCount, dID
			if p != nil && !(host == "" && upstream != model) {
				rc.Provider = providerID
				rc.Metadata["org_provider"] = "true"
				rc.Metadata["org_provider_model_match"] = model
				rc.Metadata["billing_mode"] = billingBYOK
				noteOrgUpstreamModel(rc, model, host)
				return p, upstream, nil
			}
			if err != nil {
				return nil, "", orgProviderError(model, providerID, err)
			}
			if deniedCount > 0 {
				return nil, "", keyOrgProvidersDeniedError(deniedCount, firstDeniedID)
			}
		}
		if tryPool {
			if p, upstream, ok, err := h.resolveAccountPoolProviderWithErr(ctx, rc, orgID, model); err != nil {
				errors.As(err, &resting)
				var mayFallBack *accountsRestingError
				if !errors.As(err, &mayFallBack) {
					return nil, "", err
				}
			} else if ok {
				if shouldApplyOrgProviderOverride(rc) {
					p = h.overrideWithOrgKey(rc, orgID, orgCfg, p)
				}
				return p, upstream, nil
			}
		}
	}
	provider, upstreamModel, err := h.resolveProvider(withAccountsResting(ctx, resting), rc, orgCfg, model)
	if err != nil {
		if !h.orgProvidersOnly(ctx, rc) && orgCfg != nil && orgID != "" && h.orgProviderCache != nil {
			if orgP, providerID, upstream := h.resolveOrgProvider(rc, orgID, orgCfg, model); orgP != nil {
				rc.Provider = providerID
				rc.Metadata["org_provider"] = "true"
				return orgP, upstream, nil
			}
		}
		if deniedCount > 0 {
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) || apiErr.Status != http.StatusForbidden {
				return nil, "", keyOrgProvidersDeniedError(deniedCount, firstDeniedID)
			}
		}
		var apiErr *models.APIError
		if resting != nil && errors.As(err, &apiErr) && apiErr.NotServed {
			return nil, "", resting
		}
		return nil, "", err
	}
	if shouldApplyOrgProviderOverride(rc) {
		provider = h.overrideWithOrgKey(rc, orgID, orgCfg, provider)
	}
	return provider, upstreamModel, nil
}
