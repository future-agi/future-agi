package server

import (
	"errors"
	"net/http"
	"strings"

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

// requestFallbackErr reports whether err moves a request that sent models[]
// to its next model: a rate limit or an upstream failure, as OpenRouter
// falls back, whatever failover the org configured.
// An explicit false on the effective org disables caller chains as well.
func requestFallbackErr(rc *models.RequestContext, orgCfg *tenant.OrgConfig, err error) bool {
	if !declaresFallbackPlan(rc) || !requestFallbacksEnabled(orgCfg) {
		return false
	}
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		return false
	}
	if apiErr.Status == http.StatusTooManyRequests ||
		(apiErr.Status == http.StatusForbidden && apiErr.Code != "content_blocked") ||
		apiErr.Status >= 500 {
		return true
	}
	if apiErr.Status == http.StatusNotFound {
		if apiErr.Code == "model_not_found" || strings.Contains(strings.ToLower(apiErr.Message), "no endpoints") {
			return true
		}
	}
	return false
}

// requestResolutionFallbackErr reports whether a local model-resolution error
// may move a request with models[]/fallbacks[] to its next model. Only 404
// missing-model / no-endpoints errors qualify; local 403 policy denials
// (e.g. provider_base_url_blocked or model-access denials) and 400 config
// errors always reject immediately.
func requestResolutionFallbackErr(rc *models.RequestContext, orgCfg *tenant.OrgConfig, err error) bool {
	if !declaresFallbackPlan(rc) || !requestFallbacksEnabled(orgCfg) {
		return false
	}
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		return false
	}
	if apiErr.Status == http.StatusNotFound {
		return apiErr.Code == "model_not_found" || strings.Contains(strings.ToLower(apiErr.Message), "no endpoints")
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
	if p.StatusCodesSet && routing.MatchesStatusCode(p.OnStatusCodes, err) {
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
