package server

import (
	"context"
	"fmt"
	"net/http"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// enforceAccessGroups resolves a model alias in the key's access groups and
// checks the resolved model against them. On denial it writes an OpenAI-format
// 403 and returns false. A key with no groups, or a gateway with no groups
// configured, is not restricted.
func (h *Handlers) enforceAccessGroups(w http.ResponseWriter, r *http.Request, rc *models.RequestContext) bool {
	if middleware.IsLicenseAuthorized(r.Context()) && rc.Metadata["key_access_groups"] == "" {
		rc.Metadata["key_access_groups"] = "internal"
		rc.Metadata["key_type"] = "internal"
	}

	keyGroups := splitCSV(rc.Metadata["key_access_groups"])
	if h.accessGroupChecker.IsEnabled() && len(keyGroups) > 0 {
		resolved := h.accessGroupChecker.ResolveAlias(rc.Model, keyGroups)
		if resolved != rc.Model {
			rc.RequestedModel = rc.Model
			rc.SetMetadata("model_alias", rc.Model)
			rc.Model = resolved
		}
		matchedGroup, allowed := h.accessGroupChecker.Check(rc.Model, keyGroups)
		if !allowed {
			desc := h.accessGroupChecker.DescribeAllowed(keyGroups)
			apiErr := models.ErrForbidden(
				fmt.Sprintf("Model %q is not available for this API key. %s", rc.Model, desc))
			models.WriteError(w, apiErr)
			h.observeRejection(rc, rejectReasonAccessGroup, apiErr)
			return false
		}
		if matchedGroup != "" {
			rc.SetMetadata("access_group_matched", matchedGroup)
		}
	}
	rc.Flags.AccessGroupModel = rc.Model
	return true
}

// enforceQualifiedModelAccess enforces the provider-qualified model rule once a
// provider has been resolved: if the caller wrote a "prefix/model" name whose
// prefix chose no provider (or carried extra slashes) and the name is not
// configured as written, it writes a 403 and returns false.
func (h *Handlers) enforceQualifiedModelAccess(w http.ResponseWriter, ctx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, callerModel string) bool {
	if h.qualifiedModelNameAllowed(rc, orgCfg, callerModel) {
		return true
	}
	if isScheduledReplay(ctx) {
		apiErr := models.ErrForbidden(scheduled.ErrNotAuthorized.Error())
		models.WriteError(w, apiErr)
		h.observeRejection(rc, rejectReasonAccessGroup, apiErr)
		return false
	}
	keyGroups := splitCSV(rc.Metadata["key_access_groups"])
	apiErr := models.ErrForbidden(fmt.Sprintf(
		"Model %q is not available for this API key. %s",
		providers.ResolveModelName(rc.Model), h.accessGroupChecker.DescribeAllowed(keyGroups)))
	models.WriteError(w, apiErr)
	h.observeRejection(rc, rejectReasonAccessGroup, apiErr)
	return false
}

// qualifiedModelNameAllowed checks, for a key with access groups, a
// provider-qualified model name the caller wrote ("prefix/model") once its
// provider is resolved. The group check saw the whole name while providers may
// strip the prefix before calling upstream. A caller's qualified name passes
// only when the gateway or organization configuration lists it as written, or
// when its prefix is the provider it resolved to (with no extra '/' unless that
// provider explicitly lists the remainder).
//
// Configured means the gateway's or organization's own configuration as loaded:
// a global provider's model list or model_map, the organization's model_map or
// enabled provider model lists, a routing target, or the model list of the
// connected account that was selected for the request (an OpenRouter account
// lists "openai/<model>", which it is sent whole). Nothing the caller sends,
// metadata included, counts. Names renamed by configuration (an alias or
// complexity routing) are not the caller's and are not checked again.
func (h *Handlers) qualifiedModelNameAllowed(rc *models.RequestContext, orgCfg *tenant.OrgConfig, callerModel string) bool {
	keyGroups := splitCSV(rc.Metadata["key_access_groups"])
	if !h.accessGroupChecker.IsEnabled() || len(keyGroups) == 0 {
		return true
	}
	prefix, rest, qualified := strings.Cut(callerModel, "/")
	if !qualified || rc.Model != callerModel {
		return true
	}
	if rc.FallbackModel != "" || rc.Flags.UpstreamOverride.Upstream != "" || (rc.RoutedModel != "" && rc.RoutedModel != callerModel) {
		return true
	}
	if containsFold(h.registry.ProvidersFor(rc.Model), rc.Provider) {
		return true
	}
	if pid, ok := rc.OrgModelMap[rc.Model]; ok && strings.EqualFold(pid, rc.Provider) {
		return true
	}
	if orgProviderListsModelFor(orgCfg, rc.Provider, rc.Model) {
		return true
	}
	if h.accountPoolMgr != nil && h.accountPoolMgr.AccountServes(rc.Metadata["account_pool_id"], rc.Provider, rc.Model) {
		return true
	}
	if router := h.registry.Router(); router != nil && containsFold(router.PickableTargets(rc.Model, false, func(string) bool { return true }), rc.Provider) {
		return true
	}
	if strings.EqualFold(prefix, rc.Provider) {
		if !strings.Contains(rest, "/") {
			return true
		}
		if containsFold(h.registry.ProvidersFor(rest), rc.Provider) || orgProviderListsModelFor(orgCfg, rc.Provider, rest) {
			return true
		}
	}
	return false
}

func containsFold(items []string, target string) bool {
	for _, item := range items {
		if strings.EqualFold(item, target) {
			return true
		}
	}
	return false
}

func orgProviderListsModelFor(orgCfg *tenant.OrgConfig, providerID, model string) bool {
	if orgCfg == nil {
		return false
	}
	for id, pcfg := range orgCfg.Providers {
		if strings.EqualFold(id, providerID) && pcfg != nil && pcfg.Enabled && pcfg.HasCredentials() && slices.Contains(pcfg.Models, model) {
			return true
		}
	}
	return false
}
