package server

import (
	"context"
	"fmt"
	"strings"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Request metadata keys holding the presented key's ACL, written by
// peekKeyOrgID before routing in the form the auth plugin writes
// auth_allowed_providers (plugins/auth/auth.go). Callers cannot set them:
// caller metadata refuses the auth_ prefix (isBlockedMetadataKey).
const (
	metaKeyAllowedProviders = "auth_allowed_providers"
	metaKeyAllowedModels    = "auth_allowed_models"
	metaQueuedOrgProvider   = "queued_org_provider"
)

// recordKeyACL copies the key's allowed providers and models into rc as
// comma lists, so the provider-ACL exits and eligibility see them before
// the provider is called. A key with no restriction writes nothing.
func recordKeyACL(rc *models.RequestContext, key authpkg.KeyPeek) {
	if len(key.AllowedProviders) > 0 {
		rc.Metadata[metaKeyAllowedProviders] = strings.Join(key.AllowedProviders, ",")
	}
	if len(key.AllowedModels) > 0 {
		rc.Metadata[metaKeyAllowedModels] = strings.Join(key.AllowedModels, ",")
	}
}

// keyProviderACL is the per-key provider ACL of an endpoint that routes to
// a provider: once the provider is resolved and before it is
// called, a key whose allowed_providers does not name rc.Provider is
// refused with 403. A restricted key is refused when no provider was
// recorded at all: every resolution records one today, and a path that
// stops doing so must not let the key through. Operator internal keys with
// an explicit provider list are held to the same rule; internal keys with
// no provider list remain unrestricted.
func (h *Handlers) keyProviderACL(rc *models.RequestContext) *models.APIError {
	allowed, ok := rc.Metadata[metaKeyAllowedProviders]
	switch {
	case !ok:
		return nil
	case rc.Provider == "":
		return models.ErrForbidden("API key does not have access to an unresolved provider")
	case eligibility.CSVContains(allowed, rc.Provider):
		return nil
	}
	return errKeyProviderDenied(rc.Provider)
}

// admitRoute is the check of an endpoint that resolves a provider without
// chat's routing, made once p, the instance to call on rc.Provider with
// model, is final: the key's rules on the routed model and the provider, then
// the org's on the provider.
func (h *Handlers) admitRoute(rc *models.RequestContext, orgCfg *tenant.OrgConfig, model string, p providers.Provider) *models.APIError {
	if apiErr := h.routedModelACL(rc); apiErr != nil {
		return apiErr
	}
	if apiErr := h.keyProviderACL(rc); apiErr != nil {
		return apiErr
	}
	h.noteEndedModel(rc, orgCfg, rc.Provider, model)
	return h.orgPolicyRefusal(rc, orgCfg, rc.Provider, model, p)
}

// keyAccessGroups is chat's first routing step (resolveRoute step 1) for an
// API that names its model but is not routed (the Assistants API): on a
// gateway with access groups, a key that has some has an alias its groups
// define resolved (rc.Model becomes the model it stands for, which is the
// model sent), and is refused with chat's answer when its groups do not
// hold the model, before the provider is resolved. A request that names no
// model passes.
func (h *Handlers) keyAccessGroups(rc *models.RequestContext) *models.APIError {
	groups := splitCSV(rc.Metadata["key_access_groups"])
	if rc.Model == "" || !h.accessGroupChecker.IsEnabled() || len(groups) == 0 {
		return nil
	}
	if resolved := h.accessGroupChecker.ResolveAlias(rc.Model, groups); resolved != rc.Model {
		rc.SetMetadata("model_alias", rc.Model)
		rc.Model = resolved
	}
	matched, allowed := h.accessGroupChecker.Check(rc.Model, groups)
	if !allowed {
		return h.errModelNotInAccessGroups(rc.Model, groups)
	}
	if matched != "" {
		rc.SetMetadata("access_group_matched", matched)
	}
	return nil
}

// routedModelACL holds a key to its access groups and allowed_models on the
// model a routing override sent the request to (rc.RoutedModel), as chat's
// routing step 1 and checkEligibility hold it on the model it named: both
// must be allowed, so an alias never widens access (OME-1005). The refusal
// has the status and code a direct request for the routed model gets (403
// permission_denied for access groups, 403 model_not_permitted for
// allowed_models) and names the requested model, not the routed one.
func (h *Handlers) routedModelACL(rc *models.RequestContext) *models.APIError {
	return h.routedModelACLFor(rc, rc.RoutedModel)
}

// routedModelACLFor is routedModelACL on routed, a model the request is sent
// to in place of rc.Model: its routing override's, or a failover pick's or
// model fallback hop's (OME-1057).
func (h *Handlers) routedModelACLFor(rc *models.RequestContext, routed string) *models.APIError {
	if routed == "" || routed == rc.Model {
		return nil
	}
	if groups := splitCSV(rc.Metadata["key_access_groups"]); h.accessGroupChecker.IsEnabled() && len(groups) > 0 {
		if _, allowed := h.accessGroupChecker.Check(routed, groups); !allowed {
			return models.ErrForbidden(fmt.Sprintf("Model %q is routed to a model that is not available for this API key.", rc.Model))
		}
	}
	if allowed := rc.Metadata[metaKeyAllowedModels]; allowed != "" && !eligibility.CSVContains(allowed, routed) {
		return (&Verdict{Code: eligibility.CodeKeyModelDenied,
			Message: fmt.Sprintf("API key does not have access to model: %s (it is routed to a model the key may not use)", rc.Model)}).apiError()
	}
	return nil
}

// errModelNotInAccessGroups is the 403 for a key whose access groups do not
// hold model, as chat answers it (resolveRoute step 1).
func (h *Handlers) errModelNotInAccessGroups(model string, groups []string) *models.APIError {
	return models.ErrForbidden(fmt.Sprintf("Model %q is not available for this API key. %s",
		model, h.accessGroupChecker.DescribeAllowed(groups)))
}

// keyModelACL is the per-key model ACL of an API that names its model but is
// not routed (the Assistants API: an assistant's model, a run's model
// override), on rc.Model. A key whose allowed_models, or whose access groups,
// do not name the model is refused before the provider is called with the
// answer chat gives the same key and model (eligibility rule 1 on an
// explicit route, as judge runs it: 403 model_not_permitted,
// metadata.reason key_model_denied). A request that names no model, and a
// key with no model list and no access groups, pass. Internal keys are held
// to their model list, as on chat.
//
// A run that names no model, and tool outputs that continue a run, run on
// the model stored on the assistant or the run: storedModelACL reads it and
// checks it here for a key held to some models.
func (h *Handlers) keyModelACL(rc *models.RequestContext) *models.APIError {
	if rc.Model == "" {
		return nil
	}
	in := eligibility.Input{
		Model: rc.Model,
		Key:   eligibility.KeyACL{AllowedModels: rc.Metadata[metaKeyAllowedModels]},
	}
	if groups := rc.Metadata["key_access_groups"]; groups != "" && h.accessGroupChecker.IsEnabled() {
		in.Key.Groups, in.Key.GroupCheck = splitCSV(groups), h.accessGroupChecker
	}
	code, reason := eligibility.CheckKeyACL(&in)
	if code == "" {
		return nil
	}
	return (&Verdict{Code: code, Message: reason}).apiError()
}

// enforceKeyModelACL applies license internal-group pinning, key access-group
// alias resolution & enforcement, and per-key allowed_models ACL on rc.Model
// for non-chat endpoints (embeddings, images, audio, rerank, OCR, responses,
// completions).
func (h *Handlers) enforceKeyModelACL(ctx context.Context, rc *models.RequestContext) *models.APIError {
	applyLicenseInternalGroup(ctx, rc)
	if apiErr := h.keyAccessGroups(rc); apiErr != nil {
		return apiErr
	}
	return h.keyModelACL(rc)
}

// errKeyProviderDenied is the 403 for a key that may not use providerID,
// with the message every provider-ACL exit uses.
func errKeyProviderDenied(providerID string) *models.APIError {
	return models.ErrForbidden("API key does not have access to provider: " + providerID)
}

// errKeyNoAllowedProvider is the neutral 403 returned when no candidate
// provider for the requested model is allowed by the key's allowed_providers
// list, without naming any disallowed provider.
func errKeyNoAllowedProvider() *models.APIError {
	return models.ErrForbidden("API key does not have access to any provider for this model")
}
