package server

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// RouteResult is how resolveRoute reached its provider.
type RouteResult struct {
	// AutoDecision is set when the request asked for model "auto".
	AutoDecision *routing.AutoDecision
	// ProviderLocked is set when a provider-lock header chose the provider.
	ProviderLocked bool
	// KeyBound is set when the provider is already the instance the key may
	// call (providerForKey), so the org provider override was skipped.
	KeyBound bool
}

// resolveRoute picks the provider for a chat request: model access groups,
// provider lock, auto routing, complexity routing, provider resolution, the
// org provider override, the key's provider ACL and checkEligibility on the
// route reached, explicit or auto-chosen, in that order (call-order step
// 11). It writes
// the routing metadata on rc and may rewrite rc.Model and rc.Request.Model.
// An error is the response to send.
//
// The org comes from rc.Metadata["org_id"], which the caller must set first:
// ChatCompletion does, from the request's key. A caller that has not set it
// gets org-less routing (no org-first resolution, no org override) and no
// error. endpoint names the API surface, in rc.EndpointType's vocabulary
// ("chat" for ChatCompletion); it is reserved for per-surface eligibility and
// unused today. The result is returned by value so the chat hot path
// allocates nothing for it.
//
// The provider-ACL exit below reads auth_allowed_providers, which
// peekKeyOrgID records from the request's key before routing.
func (h *Handlers) resolveRoute(ctx context.Context, r *http.Request, rc *models.RequestContext, orgCfg *tenant.OrgConfig, endpoint string) (providers.Provider, RouteResult, error) {
	if err := h.unbuiltOrgError(rc, orgCfg); err != nil {
		return nil, RouteResult{}, err
	}
	applyConfigFallback(r.Context(), rc)
	suppressDisabledRequestFallbacks(rc, orgCfg)
	orgID := rc.Metadata["org_id"]
	var route RouteResult

	applyLicenseInternalGroup(r.Context(), rc)

	// 1. Model access group alias resolution and access check. The literal
	// auto is not checked: eligibility judges the key's groups on every auto
	// candidate.
	keyGroups := splitCSV(rc.Metadata["key_access_groups"])
	if h.accessGroupChecker.IsEnabled() && len(keyGroups) > 0 {
		resolved := h.accessGroupChecker.ResolveAlias(rc.Model, keyGroups)
		if resolved != rc.Model {
			rc.SetMetadata("model_alias", rc.Model)
			rc.Model = resolved
			rc.Request.Model = resolved
		}
		if !routing.IsAutoModel(rc.Model) {
			matchedGroup, allowed := h.accessGroupChecker.Check(rc.Model, keyGroups)
			if !allowed && isScheduledReplay(ctx) {
				return nil, RouteResult{}, models.ErrForbidden(scheduled.ErrNotAuthorized.Error())
			}
			if !allowed {
				return nil, RouteResult{}, h.errModelNotInAccessGroups(rc.Model, keyGroups)
			}
			if matchedGroup != "" {
				rc.SetMetadata("access_group_matched", matchedGroup)
			}
		}
	}
	rc.Flags.AccessGroupModel = rc.Model
	if schedKey, schedRefusal := scheduledCurrentKey(ctx); schedRefusal != nil {
		return nil, RouteResult{}, schedRefusal
	} else if schedKey != nil && (!schedKey.CanAccessModel(rc.Model) || h.scheduledGroupDenies(schedKey, rc.Model)) {
		return nil, RouteResult{}, models.ErrForbidden(scheduled.ErrNotAuthorized.Error())
	}

	// 2. Provider locking — bypasses all routing if set.
	var lockedProvider providers.Provider
	if h.providerLockResolver != nil && h.providerLockResolver.IsEnabled() {
		if asked := strings.TrimSpace(h.providerLockResolver.ExtractLock(rc, r.Header)); asked != "" {
			// Recorded before it is judged: a refused lock's request-log row
			// names the provider it asked for (routeRefused).
			rc.SetMetadata("provider_lock_target", asked)
		}
	}
	lockTarget, lockErr := h.requestedProviderLock(rc, r.Header, orgCfg)
	if lockErr != nil {
		return nil, RouteResult{}, lockErr
	}
	{
		if lockTarget != "" {
			p, ok := h.registry.GetProvider(lockTarget)
			if !ok && !h.orgOnlyLockTarget(ctx, rc, orgCfg, lockTarget) {
				return nil, RouteResult{}, models.ErrNotFound("provider_not_found",
					fmt.Sprintf("Locked provider %q not found", lockTarget))
			}
			// For an org-only id p is nil: providerForKey builds the org's own
			// instance or refuses, and never returns the nil global (an id the
			// registry does not hold is never managed).
			p, err := h.providerForKey(ctx, rc, orgID, orgCfg, lockTarget, p, rc.Model)
			if err != nil {
				if errors.Is(err, errProviderNotPermitted) {
					if h.catalog == nil && ok && !h.registry.IsManaged(lockTarget) && h.configuredProvidersBarred(ctx, rc) {
						return nil, RouteResult{}, &models.APIError{
							Status:  http.StatusForbidden,
							Type:    models.ErrTypePermission,
							Code:    "provider_lock_not_allowed",
							Message: fmt.Sprintf("Provider lock target %q is not configured for this organization.", lockTarget),
						}
					}
					// Locking selects a provider, not a different model-error
					// contract. Keep genuine provider denials, but classify
					// unknown models, disabled credits and key restrictions.
					classified := h.modelNotServed(rc, orgCfg, rc.Model)
					if classified.Code != "permission_denied" {
						err = classified
					} else {
						err = models.ErrForbidden(fmt.Sprintf("provider %q is not available for this API key", lockTarget))
					}
				}
				return nil, RouteResult{}, err
			}
			// A key served from the gateway's own providers (an internal or
			// licence-authorized key, on a gateway with keys) is served only
			// a model the locked provider knows, as it is without the lock
			// (resolveRegistryModel).
			if h.keyStore != nil && !h.orgProvidersOnly(ctx, rc) && !h.registry.KnowsModel(lockTarget, rc.Model, h.catalogueKnows) {
				return nil, RouteResult{}, models.ErrNotFound("model_not_found",
					fmt.Sprintf("model %q is not served by provider %q", rc.Model, lockTarget))
			}
			route.KeyBound = h.orgProvidersOnly(ctx, rc)
			route.ProviderLocked = true
			lockedProvider = p
			rc.Provider = lockTarget
			rc.SetMetadata("provider_locked", "true")
			rc.ProviderLocked = true
			rc.LockedProvider = lockTarget
		}
	}

	// 3. Auto routing: `model: "auto"` asks the gateway to choose. Never for
	// a delegated Console run, which calls only the models its grant names
	// (console_run_cap.go): its route is refused below instead.
	if !route.ProviderLocked && !rc.ModelCap.Capped && routing.IsAutoModel(rc.Model) {
		d, err := h.routeAuto(ctx, r, rc, orgCfg)
		if err != nil {
			return nil, RouteResult{}, autoErrorResponse(err)
		}
		route.AutoDecision = d
	}

	// 4. Complexity-based routing (only if not provider-locked or auto-routed,
	// and never for a delegated Console run).
	if !route.ProviderLocked && route.AutoDecision == nil && !rc.ModelCap.Capped && h.complexityAnalyzer.IsEnabled() && !strings.Contains(rc.Model, "/") {
		if override := r.Header.Get("x-agentcc-complexity-override"); override != "" {
			rc.SetMetadata("complexity_override", override)
		}
		result := admissionComplexity(rc, h.complexityAnalyzer, "global", h.complexityAnalyzer.Analyze(rc.Request))
		originalModel := rc.Model
		rc.Model = result.Model
		rc.Request.Model = result.Model
		routing.SetComplexityMetadata(rc, result, originalModel)
		if result.Provider != "" {
			rc.SetMetadata("complexity_provider", result.Provider)
		}
	}

	// A delegated Console run is routed only under a model its grant names,
	// after the last step that can rename rc.Model, and never to an org Model
	// Map entry that sends another model in that name (console_run_cap.go).
	if apiErr := consoleRunRouteRefusal(rc, orgCfg); apiErr != nil {
		return nil, RouteResult{}, apiErr
	}
	routedModel := rc.Request.Model

	// Resolve provider (with load balancing and failover if configured).
	var provider providers.Provider
	if route.ProviderLocked {
		provider = lockedProvider
	} else if p, ok := h.autoManagedProvider(ctx, rc, orgCfg, route.AutoDecision); ok {
		provider = p
		route.KeyBound = true
	} else {
		var err error
		// Chat's routed model is already on rc.Request.
		provider, _, err = h.resolveProviderOrgFirst(ctx, rc, orgID, orgCfg, rc.Request.Model)
		if err != nil {
			return nil, RouteResult{}, err
		}
	}
	// Nor may resolution substitute another model for a Console run's
	// (console_run_cap.go).
	if apiErr := consoleRunResolvedRefusal(rc, routedModel); apiErr != nil {
		return nil, RouteResult{}, apiErr
	}
	// A routing override may not send the request to a model the key's
	// access groups or allowed_models leave out (OME-1005): step 1 and
	// checkEligibility judge the model it named.
	if apiErr := h.routedModelACL(rc); apiErr != nil {
		return nil, RouteResult{}, apiErr
	}

	// Internal service keys: skip org provider override and ACL enforcement.
	// They resolve from global config.yaml providers only.
	if shouldApplyOrgProviderOverride(rc) && !route.KeyBound {
		resolved := provider
		provider = h.applyOrgProviderOverride(orgID, orgCfg, rc.Provider, provider, rc.Flags.AdmissionDryRun != nil)
		if provider != resolved {
			rc.Metadata["billing_mode"] = billingBYOK
		}
	}
	if rc.Metadata["key_type"] != "internal" {
		// Enforce provider ACL after routing (auth plugin stores allowed providers).
		if allowedCSV, ok := rc.Metadata["auth_allowed_providers"]; ok && rc.Provider != "" {
			allowed := false
			for _, p := range splitCSV(allowedCSV) {
				if p == rc.Provider {
					allowed = true
					break
				}
			}
			if !allowed {
				return nil, RouteResult{}, models.ErrForbidden("API key does not have access to provider: " + rc.Provider)
			}
		}
	}
	// The route is chosen: fix the identity the request's fallback plan is
	// resolved for, before admission judges that plan and before any attempt
	// (fallback_plan.go).
	fixFallbackRoute(rc)
	// An auto-chosen route passed as a candidate; it is judged again as the
	// route, so it takes its verdict's endpoint set and data policy.
	if v := h.checkEligibility(rc, orgCfg, rc.Provider, rc.Request.Model, provider); v != nil {
		return nil, RouteResult{}, v.apiError()
	}
	return provider, route, nil
}

// orgOnlyLockTarget reports whether a provider lock naming id, which the
// gateway's own registry does not hold, names one of the org's own providers
// for a key that may use only those (orgProvidersOnly): "one provider the
// key may use", as the lock is documented. providerForKey then builds the
// org's instance or refuses it, as it does for a lock to an id the gateway
// shares with the org. Internal keys and licence-authorized requests resolve
// from the gateway's own providers only, so for them the id stays not found.
func (h *Handlers) orgOnlyLockTarget(ctx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, id string) bool {
	return orgCfg != nil && orgCfg.Providers[id] != nil && h.orgProvidersOnly(ctx, rc)
}

// applyLicenseInternalGroup holds a request a license authorized, which has
// no key and so no access groups of its own, to the gateway's "internal"
// access group as an internal service key: the access-group check and alias
// resolution that follow judge it by that group. Chat's routing
// (resolveRoute) and the Assistants API (resolveAssistantsProvider) both run
// it first, before they check the request's access groups. Inside the
// pipeline the auth plugin records the same for the request.
func applyLicenseInternalGroup(ctx context.Context, rc *models.RequestContext) {
	if middleware.IsLicenseAuthorized(ctx) && rc.Metadata["key_access_groups"] == "" {
		rc.Metadata["key_access_groups"] = "internal"
		rc.Metadata["key_type"] = "internal"
	}
}

// requestedProviderLock applies the routing settings for just this request.
// The shared resolver stays immutable across organizations. A lock asked for
// while locking is off, or one naming no provider, is refused rather than
// ignored; an organization's own lists apply only when its lock is enabled
// and can only narrow the operator policy (ValidateForOrg).
func (h *Handlers) requestedProviderLock(rc *models.RequestContext, header http.Header, orgCfg *tenant.OrgConfig) (string, *models.APIError) {
	var orgLock *tenant.ProviderLockConfig
	if orgCfg != nil && orgCfg.Routing != nil {
		orgLock = orgCfg.Routing.ProviderLock
	}
	_, fromMetadata := rc.Metadata["provider_lock"]
	requested := fromMetadata || len(header.Values("x-agentcc-provider-lock")) > 0
	if !requested {
		return "", nil
	}
	resolver := h.providerLockResolver
	if resolver == nil || !resolver.IsEnabled() {
		return "", models.ErrBadRequest("provider_lock_disabled", "Provider locking is disabled for this request.")
	}
	target := strings.TrimSpace(resolver.ExtractLock(rc, header))
	if target == "" {
		return "", models.ErrBadRequest("invalid_provider_lock", "A provider lock requires a provider ID.")
	}
	var allowed, denied []string
	if orgLock != nil && orgLock.Enabled {
		allowed = orgLock.AllowedProviders
		denied = orgLock.DenyProviders
	}
	if err := resolver.ValidateForOrg(target, allowed, denied); err != nil {
		return "", models.ErrForbidden(err.Error())
	}
	return target, nil
}
