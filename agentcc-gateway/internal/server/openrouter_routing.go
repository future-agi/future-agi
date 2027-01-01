package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// parseOpenRouterRouting extracts OpenRouter-compatible per-request routing
// options (`models`, `fallbacks`) from req.Extra, removes those gateway-managed
// keys so upstream providers do not reject them as unknown fields, and
// populates req.Model (when omitted alongside `models`) and rc.CallerFallbacks.
func parseOpenRouterRouting(req *models.ChatCompletionRequest, rc *models.RequestContext) *models.APIError {
	if req == nil || len(req.Extra) == 0 {
		return nil
	}

	var candidates []string
	seen := make(map[string]bool)
	addCandidate := func(m string) {
		m = strings.TrimSpace(m)
		if m == "" || seen[m] {
			return
		}
		seen[m] = true
		candidates = append(candidates, m)
	}

	if rawModels, ok := req.Extra["models"]; ok {
		delete(req.Extra, "models")
		trimmed := strings.TrimSpace(string(rawModels))
		if trimmed != "" && trimmed != "null" {
			var list []string
			if err := json.Unmarshal(rawModels, &list); err != nil {
				return models.ErrBadRequest("invalid_models", "models must be an array of model ID strings")
			}
			for _, m := range list {
				addCandidate(m)
			}
		}
	}

	if rawFallbacks, ok := req.Extra["fallbacks"]; ok {
		delete(req.Extra, "fallbacks")
		trimmed := strings.TrimSpace(string(rawFallbacks))
		if trimmed != "" && trimmed != "null" {
			var items []json.RawMessage
			if err := json.Unmarshal(rawFallbacks, &items); err != nil {
				return models.ErrBadRequest("invalid_fallbacks", "fallbacks must be an array of model IDs or {model} objects")
			}
			for i, item := range items {
				var asStr string
				if err := json.Unmarshal(item, &asStr); err == nil {
					if strings.TrimSpace(asStr) == "" {
						return models.ErrBadRequest("invalid_fallbacks", fmt.Sprintf("fallbacks[%d] must be a non-empty model ID", i))
					}
					addCandidate(asStr)
					continue
				}
				var asObj struct {
					Model string `json:"model"`
				}
				if err := json.Unmarshal(item, &asObj); err != nil || strings.TrimSpace(asObj.Model) == "" {
					return models.ErrBadRequest("invalid_fallbacks", fmt.Sprintf("fallbacks[%d] must specify a non-empty model field", i))
				}
				addCandidate(asObj.Model)
			}
		}
	}

	if req.Model == "" && len(candidates) > 0 {
		req.Model = candidates[0]
		candidates = candidates[1:]
	}

	if len(candidates) > 0 {
		fallbacks := make([]string, 0, len(candidates))
		for _, m := range candidates {
			if m == req.Model {
				continue
			}
			fallbacks = append(fallbacks, m)
		}
		if len(fallbacks) > 0 {
			rc.CallerFallbacks = fallbacks
		}
	}

	return nil
}

// stripModelVariantSuffix strips recognized OpenRouter routing variant suffixes
// (`:nitro`, `:floor`) from model and returns the base model and variant name.
func stripModelVariantSuffix(model string) (base, variant string, ok bool) {
	for _, suffix := range []string{":nitro", ":floor"} {
		if strings.HasSuffix(model, suffix) {
			trimmed := strings.TrimSuffix(model, suffix)
			if trimmed != "" {
				return trimmed, strings.TrimPrefix(suffix, ":"), true
			}
		}
	}
	return model, "", false
}

// callerFallbackEligible reports whether an upstream error should advance to
// the next model in a caller-supplied `models` / `fallbacks` list.
// Gateway-enforced rejections (tool refusals, dispatch rejections such as
// auth/RBAC/budget/guardrail) and malformed client payloads (400) never fall
// through; provider unavailability, model-not-found (404), upstream 403,
// rate limits (429), 5xx, and timeouts do.
func callerFallbackEligible(err error) bool {
	if routing.LacksTool(err) {
		return true
	}
	if err == nil || routing.DispatchRejection(err) != nil || isGatewayToolRequestError(err) {
		return false
	}
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		switch apiErr.Status {
		case http.StatusForbidden, http.StatusNotFound, http.StatusTooManyRequests, http.StatusRequestTimeout:
			return true
		default:
			return apiErr.Status >= 500
		}
	}
	return errors.Is(err, context.DeadlineExceeded)
}

type asyncJobContextKey struct{}

func withAsyncJobContext(ctx context.Context) context.Context {
	return context.WithValue(ctx, asyncJobContextKey{}, true)
}

func isAsyncJobContext(ctx context.Context) bool {
	v, _ := ctx.Value(asyncJobContextKey{}).(bool)
	return v
}

// resolveModelTimeoutFor returns the per-model timeout configured for model
// (org routing model_timeouts > config.yaml model_timeouts), clamped to
// maxCeiling (when > 0), along with whether a model-specific timeout was configured.
func (h *Handlers) resolveModelTimeoutFor(orgCfg *tenant.OrgConfig, model string, maxCeiling time.Duration) (time.Duration, bool) {
	if model == "" {
		return 0, false
	}
	d, ok := h.orgModelTimeoutFor(orgCfg, model)
	if !ok {
		d, ok = h.configModelTimeout(orgCfg, model)
	}
	if ok && maxCeiling > 0 && d > maxCeiling {
		d = maxCeiling
	}
	return d, ok
}

// hasMultiAttemptPlan reports whether rc may execute more than one upstream
// attempt (via model fallbacks, multi-target provider failover, or
// same-provider retries). Single-shot requests return false so their outer
// timeout remains strictly bounded to their resolved timeout.
func (h *Handlers) hasMultiAttemptPlan(rc *models.RequestContext, orgCfg *tenant.OrgConfig, retryOverrides routing.RetryOverrides) bool {
	if rc == nil {
		return false
	}
	if h.hasOuterFallbackPlan(rc) || (!rc.ModelCap.Capped && routing.IsAutoModel(rc.Model)) {
		return true
	}
	modelsToCheck := []string{rc.Model}
	if rc.RoutedModel != "" && rc.RoutedModel != rc.Model {
		modelsToCheck = append(modelsToCheck, rc.RoutedModel)
	}
	if rc.Request != nil && rc.Request.Model != "" && rc.Request.Model != rc.Model && rc.Request.Model != rc.RoutedModel {
		modelsToCheck = append(modelsToCheck, rc.Request.Model)
	}
	fo := h.effectiveFailover(orgCfg)
	var router *routing.Router
	if h.registry != nil {
		router = h.registry.Router()
	}
	failoverAllowed := !rc.ProviderLocked && (rc.Routing.FallbackPolicy == nil || !rc.Routing.FallbackPolicy.Disabled)
	if failoverAllowed {
		if fo != nil && fo.IsEnabled() {
			cfg, _ := fo.Settings()
			if cfg.MaxAttempts > 1 && router != nil {
				for _, m := range modelsToCheck {
					if router.TargetCount(m) > 1 {
						return true
					}
				}
			}
		}
		if orgCfg != nil && orgCfg.Routing != nil && orgProviderFailoverOn(orgCfg.Routing) &&
			(orgCfg.Routing.Failover.MaxAttempts == 0 || orgCfg.Routing.Failover.MaxAttempts > 1) &&
			len(orgCfg.Providers) > 1 {
			return true
		}
	}
	if !retryOverrides.Disabled && retryOverrides.MaxAttempts != 1 {
		if retryOverrides.AllowEnable {
			return true
		}
		if orgCfg != nil && orgCfg.Routing != nil && orgCfg.Routing.Retry != nil && orgCfg.Routing.Retry.Enabled {
			return true
		}
		if failoverAllowed && fo != nil && fo.IsEnabled() {
			_, retryer := fo.Settings()
			if retryer != nil && retryer.IsEnabled() && router != nil {
				for _, m := range modelsToCheck {
					if router.HasTargets(m) {
						return true
					}
				}
			}
		}
	}
	return false
}

// resolveOuterTimeoutFor returns the outer timeout for a request given its
// resolved primary timeout. Explicit caller x-agentcc-timeout headers always
// cap the entire request and are never widened. Single-shot requests keep
// timeout unchanged.
//
// When another attempt can follow (model fallback, provider failover, or
// retry):
//   - Non-stream requests keep at least defaultTimeout (clamped to maxTimeout)
//     so a short primary model_timeouts leaves room for later hops.
//   - Stream requests raise the outer WithStreamLimit silence ceiling up to
//     server.max_request_timeout (or 2*timeout when maxTimeout is unset) so
//     live's silence timer stays strictly longer than any single attempt's
//     attemptTimeout (including when defaultTimeout == modelLimit or across
//     retry backoff delays); each attempt is still bounded per-attempt in
//     withModelAttemptTimeout/waitForStreamStart, and openRoutedStream restores
//     live's silence limit to the serving model's timeout once output begins.
func (h *Handlers) resolveOuterTimeoutFor(r *http.Request, rc *models.RequestContext, orgCfg *tenant.OrgConfig, retryOverrides routing.RetryOverrides, timeout time.Duration, stream bool) time.Duration {
	outer := timeout
	if _, hasHeader := middleware.RequestTimeoutHeader(r); hasHeader {
		return outer
	}
	if !h.hasMultiAttemptPlan(rc, orgCfg, retryOverrides) {
		return outer
	}
	if def := h.clampTimeout(h.defaultTimeout); def > outer {
		outer = def
	}
	if !stream {
		return outer
	}
	if h.maxTimeout > outer {
		return h.maxTimeout
	}
	if h.maxTimeout == 0 && outer > 0 {
		return 2 * outer
	}
	return outer
}

// streamAttemptIdleTimeout returns the silence timeout for a single committed
// stream attempt (model_timeouts > server default, clamped to maxTimeout), or
// 0 when a caller timeout header or async job controls the timeout.
func (h *Handlers) streamAttemptIdleTimeout(ctx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, asked, model string) time.Duration {
	if rc == nil || !rc.IsStream || isAsyncJobContext(ctx) {
		return 0
	}
	if len(rc.RequestHeaders) > 0 {
		if _, hasHeader := middleware.RequestTimeoutHeader(&http.Request{Header: rc.RequestHeaders}); hasHeader {
			return 0
		}
	}
	if d, ok := h.resolveModelTimeoutFor(orgCfg, asked, h.maxTimeout); ok && d > 0 {
		return d
	}
	if d, ok := h.resolveModelTimeoutFor(orgCfg, model, h.maxTimeout); ok && d > 0 {
		return d
	}
	return h.clampTimeout(h.defaultTimeout)
}

// withModelAttemptTimeout derives a per-attempt context bounded by the
// model_timeouts entry (if any) of asked, the id the request or its fallback
// chain names, else of model, the one the attempt sends. asked is "" for an
// attempt at another provider than the one it was routed to. Explicit caller timeout headers
// take precedence over per-model timeouts and are already enforced on
// parentCtx, so they are never tightened here. Async jobs run past
// server.max_request_timeout up to async.max_job_timeout (already enforced on
// parentCtx), so their per-model timeout is not clamped to h.maxTimeout.
// When a streamed multi-attempt request widened its outer WithStreamLimit above
// defaultTimeout and this attempt has no model_timeouts entry, the attempt
// start/idle deadline still binds to defaultTimeout (without setting
// ExplicitTimeout so shorter provider client timeouts remain intact).
func (h *Handlers) withModelAttemptTimeout(parentCtx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, asked, model string) (context.Context, context.CancelFunc, bool) {
	if rc != nil && len(rc.RequestHeaders) > 0 {
		if _, hasHeader := middleware.RequestTimeoutHeader(&http.Request{Header: rc.RequestHeaders}); hasHeader {
			return parentCtx, func() {}, false
		}
	}
	ceiling := h.maxTimeout
	if isAsyncJobContext(parentCtx) {
		ceiling = 0
	}
	d, ok := h.resolveModelTimeoutFor(orgCfg, asked, ceiling)
	if !ok {
		d, ok = h.resolveModelTimeoutFor(orgCfg, model, ceiling)
	}
	explicit := ok && d > 0
	if !explicit && rc != nil && rc.IsStream && !isAsyncJobContext(parentCtx) {
		if def := h.clampTimeout(h.defaultTimeout); def > 0 {
			if liveLimit := models.StreamLimitTimeout(parentCtx); liveLimit > def {
				d, ok = def, true
			}
		}
	}
	if !ok || d <= 0 {
		return parentCtx, func() {}, false
	}
	ctx, cancel := context.WithTimeout(parentCtx, d)
	if explicit {
		ctx = models.WithExplicitTimeout(ctx, d)
	}
	return ctx, cancel, true
}

// wrapAttemptTimeout converts a per-attempt timeout (attemptCtx expired while
// parentCtx is still live) into a 504 gateway_timeout APIError so failover and
// model fallbacks treat it as a timeout without seeing a dead parent context.
// Real provider API errors (such as a buffered 429/4xx/5xx returned right as
// the attempt deadline expires) and non-timeout errors are preserved verbatim.
func wrapAttemptTimeout(parentCtx, attemptCtx context.Context, err error) error {
	if err == nil || routing.DispatchRejection(err) != nil {
		return err
	}
	if _, _, skipped := routing.SkippedHop(err); skipped {
		return err
	}
	if parentCtx.Err() != nil || attemptCtx.Err() != context.DeadlineExceeded {
		return err
	}
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		// Preserve any concrete provider or gateway API error (429, 4xx, 5xx,
		// provider-authored 408/504, or already-classified 504 gateway_timeout).
		// Only gateway-local pre-call/pre-send 408 timeouts (ErrEndedBeforeCall /
		// ErrEndedBeforeSend) are normalized into 504 gateway_timeout while
		// keeping NotSent/WaitedForMemory.
		if apiErr == nil || apiErr.ProviderStatus != 0 || apiErr.UpstreamStatus != 0 || apiErr.ProviderRejected ||
			apiErr.Status != http.StatusRequestTimeout || apiErr.Type != models.ErrTypeTimeout {
			return err
		}
	} else if !common.ReadTimedOut(err) && !errors.Is(err, context.Canceled) {
		return err
	}
	timeout := models.ErrGatewayTimeout("upstream provider request timed out")
	timeout.NotSent = models.NotSent(err)
	timeout.WaitedForMemory = !timeout.NotSent && models.NotTheProviders(err)
	return timeout
}
