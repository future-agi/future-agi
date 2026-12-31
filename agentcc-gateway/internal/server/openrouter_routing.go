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

// resolveOuterRequestTimeout returns the deadline for the overall request
// context. Explicit caller x-agentcc-timeout headers cap the whole request;
// otherwise, when a short per-model timeout is configured on the primary model,
// the outer context keeps at least defaultTimeout (clamped to maxTimeout) so
// configured fallback hops can still execute after a primary attempt times out.
func (h *Handlers) resolveOuterRequestTimeout(rc *models.RequestContext, r *http.Request) (outer, primary time.Duration) {
	primary = h.resolveTimeout(rc, r)
	outer = primary
	if _, hasHeader := middleware.RequestTimeoutHeader(r); !hasHeader {
		fallbackFloor := h.defaultTimeout
		if h.maxTimeout > 0 && fallbackFloor > h.maxTimeout {
			fallbackFloor = h.maxTimeout
		}
		if fallbackFloor > outer {
			outer = fallbackFloor
		}
	}
	return outer, primary
}

// withModelAttemptTimeout derives a per-attempt context bounded by the
// model_timeouts entry (if any) of asked, the id the request or its fallback
// chain names, else of model, the one the attempt sends. asked is "" for an
// attempt at another provider than the one it was routed to. Explicit caller timeout headers
// take precedence over per-model timeouts and are already enforced on
// parentCtx, so they are never tightened here. Async jobs run past
// server.max_request_timeout up to async.max_job_timeout (already enforced on
// parentCtx), so their per-model timeout is not clamped to h.maxTimeout.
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
	if !ok || d <= 0 {
		return parentCtx, func() {}, false
	}
	ctx, cancel := context.WithTimeout(parentCtx, d)
	ctx = models.WithExplicitTimeout(ctx, d)
	return ctx, cancel, true
}

// wrapAttemptTimeout converts a per-attempt timeout (attemptCtx expired while
// parentCtx is still live) into a 504 gateway_timeout APIError so failover and
// model fallbacks treat it as a timeout without seeing a dead parent context.
func wrapAttemptTimeout(parentCtx, attemptCtx context.Context, err error) error {
	if routing.DispatchRejection(err) != nil {
		return err
	}
	if err != nil && parentCtx.Err() == nil && attemptCtx.Err() == context.DeadlineExceeded {
		timeout := models.ErrGatewayTimeout("upstream provider request timed out")
		timeout.NotSent = models.NotSent(err)
		timeout.WaitedForMemory = !timeout.NotSent && models.NotTheProviders(err)
		return timeout
	}
	return err
}
