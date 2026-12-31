package cache

import (
	"context"
	"encoding/json"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
)

// Cache-only origin markers persisted in stored ChatCompletionResponse.Extra
// so cache hits can re-verify the caller's permissions against the model and
// provider that actually produced the entry (for example after a fallback).
// Both fields are always overwritten on store and stripped before returning a
// cached response to any caller.
const (
	servedModelField    = "x_agentcc_served_model"
	servedProviderField = "x_agentcc_served_provider"
)

// HitPermissionChecker reports whether rc is allowed to receive a cached
// response produced by servedModel on servedProvider.
type HitPermissionChecker func(ctx context.Context, rc *models.RequestContext, servedModel, servedProvider string) bool

// SetHitPermissionChecker registers an additional caller-permission check
// (such as RBAC role/team or access-group checks) evaluated on every cache hit
// against the entry's recorded served model and provider.
func (p *Plugin) SetHitPermissionChecker(fn HitPermissionChecker) {
	p.hitPermissionChecker = fn
}

// servedModelFor returns the model name that admission judged for the attempt
// that produced resp, not the provider's own spelling of it (a dated version, a
// name without the provider prefix, an upstream id): permission lists hold the
// judged names.
func servedModelFor(rc *models.RequestContext, resp *models.ChatCompletionResponse) string {
	if rc != nil {
		if rc.RoutedModel != "" {
			return rc.RoutedModel
		}
		// Scheduled replays record a target's model_override only here.
		if o := rc.Flags.UpstreamOverride; o.Upstream != "" {
			if strings.HasSuffix(o.Logical, "/"+o.Upstream) {
				return o.Logical // the same model without its provider prefix
			}
			return o.Upstream
		}
		if rc.FallbackModel != "" {
			return rc.FallbackModel
		}
		if rc.Model != "" {
			return rc.Model
		}
		if rc.ResolvedModel != "" {
			return rc.ResolvedModel
		}
	}
	if resp != nil {
		return resp.Model
	}
	return ""
}

// withServedOrigin returns a copy of resp carrying the served model and
// provider in cache-only Extra fields. Any pre-existing values under those
// keys are replaced so upstream bodies cannot spoof them.
func withServedOrigin(resp *models.ChatCompletionResponse, model, provider string) *models.ChatCompletionResponse {
	if resp == nil {
		return nil
	}
	stored := *resp
	extra := make(map[string]json.RawMessage, len(resp.Extra)+2)
	for k, v := range resp.Extra {
		if k != servedModelField && k != servedProviderField {
			extra[k] = v
		}
	}
	if model != "" {
		if raw, err := json.Marshal(model); err == nil {
			extra[servedModelField] = raw
		}
	}
	if provider != "" {
		if raw, err := json.Marshal(provider); err == nil {
			extra[servedProviderField] = raw
		}
	}
	if len(extra) == 0 {
		extra = nil
	}
	stored.Extra = extra
	return &stored
}

// extractServedOrigin reads the served model and provider recorded on a cached
// response. Legacy entries without the markers fall back to resp.Model and "".
func extractServedOrigin(resp *models.ChatCompletionResponse) (model, provider string) {
	if resp == nil {
		return "", ""
	}
	if raw, ok := resp.Extra[servedModelField]; ok {
		_ = json.Unmarshal(raw, &model)
	}
	if model == "" {
		model = resp.Model
	}
	if raw, ok := resp.Extra[servedProviderField]; ok {
		_ = json.Unmarshal(raw, &provider)
	}
	return model, provider
}

// stripServedOrigin returns a copy of resp without the cache-only origin
// markers so they are never exposed to callers while the stored entry retains
// them for subsequent hits.
func stripServedOrigin(resp *models.ChatCompletionResponse) *models.ChatCompletionResponse {
	if resp == nil {
		return nil
	}
	_, hasModel := resp.Extra[servedModelField]
	_, hasProvider := resp.Extra[servedProviderField]
	if !hasModel && !hasProvider {
		return resp
	}
	served := *resp
	extra := make(map[string]json.RawMessage, len(resp.Extra))
	for k, v := range resp.Extra {
		if k != servedModelField && k != servedProviderField {
			extra[k] = v
		}
	}
	if len(extra) == 0 {
		extra = nil
	}
	served.Extra = extra
	return &served
}

// servedOriginAllowed reports whether rc's key and role permissions allow the
// served model and provider recorded on a cache entry. When disallowed, the
// cache treats the entry as a miss.
func (p *Plugin) servedOriginAllowed(ctx context.Context, rc *models.RequestContext, servedModel, servedProvider string) bool {
	if rc == nil {
		return true
	}
	if allowedProviders := rc.Metadata["auth_allowed_providers"]; allowedProviders != "" && servedProvider != "" {
		if !eligibility.CSVContains(allowedProviders, servedProvider) {
			return false
		}
	}
	if allowedModels := rc.Metadata["auth_allowed_models"]; allowedModels != "" && servedModel != "" {
		if !eligibility.CSVContains(allowedModels, servedModel) {
			return false
		}
	}
	if p.hitPermissionChecker != nil && (servedModel != "" || servedProvider != "") {
		if !p.hitPermissionChecker(ctx, rc, servedModel, servedProvider) {
			return false
		}
	}
	return true
}
