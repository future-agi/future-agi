package server

import (
	"errors"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/routing/reqopts"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The body's models[], OpenRouter's ordered fallback list: when the
// request's model fails, the gateway tries each listed model in turn, on
// BYOK and Future AGI traffic alike. Each hop is resolved, judged and held
// as a configured model fallback's is (resolveFallbackProvider,
// admitFallbackHop): a managed hop passes the managed allowlist, takes its
// own credit hold and is billed at its upstream's charge plus the markup;
// a hop the key may not use is skipped. The list, less the request's own
// model, replaces the org's and the gateway's configured chain for this
// request even when nothing is left of it (effectiveFallbackPlan), and is
// never forwarded upstream (reqopts.Parse took it out of the body).

func init() {
	reqopts.MarkSupported(reqopts.FieldModels)
	reqopts.MarkSupported(reqopts.FieldFallbacks)
}

// requestFallbacksEnabled preserves the historical unset-switch default.
func requestFallbacksEnabled(orgCfg *tenant.OrgConfig) bool {
	return orgCfg == nil || !orgCfg.Routing.FallbackSet() || orgCfg.Routing.FallbackOn()
}

// requestFallbackStatusCodes are the statuses that move a request that sent
// models[]: the default failover list, a provider's 408 and every 5xx.
var requestFallbackStatusCodes = func() []int {
	codes := []int{401, 402, 403, 404, 408, 429}
	for status := 500; status < 600; status++ {
		codes = append(codes, status)
	}
	return codes
}()

// requestFallbackErr reports whether err moves a request that sent models[]
// to its next model: a provider that refuses the key, credit, access or
// model, a rate limit or an upstream failure, whatever failover the org
// configured. A 403 for content moderation moves it too, unless its code is
// content_blocked. So does the gateway's own refusal of the model or its provider
// (none serves it, or the key or the org's rules do not allow it): the caller
// listed what to try instead, and each hop is judged for itself.
// An explicit false on the effective org disables caller chains as well.
func requestFallbackErr(rc *models.RequestContext, orgCfg *tenant.OrgConfig, err error) bool {
	if !declaresFallbackPlan(rc) || !requestFallbacksEnabled(orgCfg) {
		return false
	}
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || (apiErr.Status == http.StatusForbidden && apiErr.Code == "content_blocked") {
		return false
	}
	if routing.MatchesFailoverStatus(requestFallbackStatusCodes, err) {
		return true
	}
	if apiErr.ProviderStatus != 0 {
		return false
	}
	switch apiErr.Code {
	case "model_not_found", codeModelNotPermitted, "permission_denied":
		return true
	}
	return false
}

// requestFallbackDecision evaluates a per-request fallback policy from
// x-agentcc-config (enabled, on_status_codes, on_timeout). When decided is
// true, trigger is the final decision on whether err moves the request to
// its model fallback chain.
func requestFallbackDecision(rc *models.RequestContext, orgCfg *tenant.OrgConfig, err error) (trigger, decided bool) {
	p := rc.Routing.FallbackPolicy
	if p == nil {
		return false, false
	}
	if p.Disabled {
		return false, true
	}
	if !requestFallbacksEnabled(orgCfg) {
		return false, true
	}
	if !p.StatusCodesSet && p.OnTimeout == nil {
		return false, false
	}
	if err == nil {
		return false, true
	}
	err = noRoomAs429(rc, err)
	if p.StatusCodesSet && routing.MatchesFailoverStatus(p.OnStatusCodes, err) {
		return true, true
	}
	if p.OnTimeout != nil && *p.OnTimeout && routing.IsProviderTimeout(err) {
		return true, true
	}
	if !p.StatusCodesSet {
		if p.OnTimeout != nil && !*p.OnTimeout && routing.IsProviderTimeout(err) {
			return false, true
		}
		return false, false
	}
	return false, true
}
