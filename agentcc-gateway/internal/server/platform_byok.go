package server

import (
	"context"
	"fmt"
	"net/http"
	"strings"
	"unicode"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// platformByokMetadata is the key metadata entry, set only by the platform
// (auth_platform_byok -> key_auth_platform_byok), that authorizes an org-bound
// platform gateway key to supply a per-request provider key over the internal
// URL. The control plane reserves the auth_ prefix so tenants can never set it.
const platformByokMetadata = models.MetadataKeyPlatformBYOK

// platformProviderHintHeader optionally names the provider (e.g. "openai",
// "anthropic") that a per-request provider key belongs to when the requested
// model carries no "<provider>/" prefix.
const platformProviderHintHeader = "x-agentcc-provider"

const maxPlatformMetaLen = 255

// SetRequireInternalListenerForProviderKey configures whether per-request
// provider keys on /v1/chat/completions must arrive on the dedicated internal
// listener (true whenever Security.InternalListenAddr is configured).
func (h *Handlers) SetRequireInternalListenerForProviderKey(require bool) {
	h.requireInternalListenerForProviderKey = require
}

// platformMetadataHeaderSpecs maps incoming platform tracking headers into
// request log metadata keys. Each entry checks its canonical X-Fi-* header
// first, then its bare fallback header.
var platformMetadataHeaderSpecs = []struct {
	metaKey string
	headers []string
}{
	{metaKey: "fi_source", headers: []string{"X-Fi-Source"}},
	{metaKey: "run_type", headers: []string{"X-Fi-Run-Type", "Run-Type"}},
	{metaKey: "template_id", headers: []string{"X-Fi-Template-Id", "Template-Id"}},
	{metaKey: "dataset_id", headers: []string{"X-Fi-Dataset-Id", "Dataset-Id"}},
	{metaKey: "run_id", headers: []string{"X-Fi-Run-Id", "Run-Id"}},
	{metaKey: "workspace_id", headers: []string{"X-Fi-Workspace-Id", "Workspace-Id"}},
}

func sanitizePlatformMetaValue(raw string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return ""
	}
	var b strings.Builder
	b.Grow(len(trimmed))
	for _, r := range trimmed {
		if unicode.IsControl(r) {
			continue
		}
		if b.Len()+len(string(r)) > maxPlatformMetaLen {
			break
		}
		b.WriteRune(r)
	}
	return b.String()
}

// applyPlatformMetadataHeaders copies platform execution metadata headers
// (source, run type, template, dataset, run, workspace) into rc.Metadata so
// they are recorded in TraceRecord.Metadata and persisted in request logs.
// Only org-bound platform BYOK keys (key_auth_platform_byok == "true") may
// populate these fields from request headers so public non-platform callers
// cannot inject run_* or workspace metadata.
func applyPlatformMetadataHeaders(rc *models.RequestContext, r *http.Request) {
	if rc == nil || r == nil || rc.Metadata[platformByokMetadata] != "true" {
		return
	}
	for _, spec := range platformMetadataHeaderSpecs {
		for _, hdr := range spec.headers {
			if val := sanitizePlatformMetaValue(r.Header.Get(hdr)); val != "" {
				rc.Metadata[spec.metaKey] = val
				break
			}
		}
	}
}

// extractPlatformProviderKey reads and strips the per-request provider key
// header (x-agentcc-provider-key) and verifies that the caller is an org-bound
// platform key calling over the internal URL. The secret is immediately
// registered with rc.AddLogSecrets so it is scrubbed from all logs and errors.
func (h *Handlers) extractPlatformProviderKey(r *http.Request, rc *models.RequestContext) (string, string, *models.APIError) {
	if r == nil {
		return "", "", nil
	}
	rawKey := strings.TrimSpace(r.Header.Get(models.ProviderKeyHeader))
	r.Header.Del(models.ProviderKeyHeader)
	if rc != nil && rc.RequestHeaders != nil {
		rc.RequestHeaders.Del(models.ProviderKeyHeader)
	}
	if rawKey == "" {
		return "", "", nil
	}
	if rc != nil {
		rc.AddLogSecrets(rawKey)
	}
	if h.requireInternalListenerForProviderKey && !middleware.IsInternalListener(r.Context()) {
		return "", "", errProviderKeyHeaderNotAllowed()
	}
	if rc == nil || rc.Metadata[platformByokMetadata] != "true" {
		return "", "", errProviderKeyHeaderNotAllowed()
	}
	providerHint := strings.TrimSpace(r.Header.Get(platformProviderHintHeader))
	return rawKey, providerHint, nil
}

// inferProviderForPlatformKey chooses the provider ID and upstream model name
// for a platform call carrying a per-request provider key.
func (h *Handlers) inferProviderForPlatformKey(model, providerHint string) (string, string) {
	if hint := strings.ToLower(strings.TrimSpace(providerHint)); hint != "" {
		hint = normalizePlatformProviderID(hint)
		return hint, stripProviderPrefix(model, hint)
	}
	if prefix, bare, ok := strings.Cut(model, "/"); ok && prefix != "" && bare != "" {
		id := normalizePlatformProviderID(strings.ToLower(strings.TrimSpace(prefix)))
		return id, bare
	}
	if h.registry != nil {
		if ids := h.registry.ProvidersFor(model); len(ids) > 0 {
			return ids[0], stripProviderPrefix(model, ids[0])
		}
	}
	lower := strings.ToLower(strings.TrimSpace(model))
	switch {
	case strings.HasPrefix(lower, "gpt-"),
		strings.HasPrefix(lower, "o1"),
		strings.HasPrefix(lower, "o3"), // calendar:allow prefix match for OpenAI o3-series reasoning models
		strings.HasPrefix(lower, "o4"),
		strings.HasPrefix(lower, "chatgpt-"):
		return "openai", model
	case strings.HasPrefix(lower, "claude-"):
		return "anthropic", model
	case strings.HasPrefix(lower, "gemini-"):
		return "gemini", model
	case strings.HasPrefix(lower, "mistral-"), strings.HasPrefix(lower, "codestral"):
		return "mistral", model
	case strings.HasPrefix(lower, "grok-"):
		return "xai", model
	case strings.HasPrefix(lower, "deepseek-"):
		return "deepseek", model
	case strings.HasPrefix(lower, "command-"):
		return "cohere", model
	default:
		return "", model
	}
}

func normalizePlatformProviderID(raw string) string {
	switch raw {
	case "google", "google_ai_studio":
		return "gemini"
	case "together_ai":
		return "together"
	case "fireworks_ai":
		return "fireworks"
	default:
		return raw
	}
}

// resolveProviderWithPlatformKey builds a transient provider bound to the
// caller's org using the authorized per-request provider key. The org's
// provider lock and data policy hold on it when the org extends them to every
// endpoint (orgPolicyRefusal). The provider is closed automatically when the
// request context finishes.
func (h *Handlers) resolveProviderWithPlatformKey(
	_ context.Context,
	rc *models.RequestContext,
	orgID string,
	orgCfg *tenant.OrgConfig,
	model string,
	rawProviderKey string,
	providerHint string,
) (providers.Provider, string, error) {
	if h.orgProviderCache == nil {
		return nil, "", models.ErrBadRequest("provider_cache_unavailable", "Per-request provider keys require org provider support")
	}
	providerID, upstreamModel := h.inferProviderForPlatformKey(model, providerHint)
	if providerID == "" {
		return nil, "", models.ErrNotFound("model_not_found", fmt.Sprintf("could not determine provider for model %q", model))
	}
	if !h.keyProviderAllowed(rc, providerID) {
		return nil, "", models.ErrForbidden("API key does not have access to provider: " + providerID)
	}
	var tenantCfg *tenant.ProviderConfig
	if orgCfg != nil && orgCfg.Providers != nil {
		if existing, ok := orgCfg.Providers[providerID]; ok && existing != nil {
			tenantCfg = existing
		}
	}
	p, err := h.orgProviderCache.CreateTransientWithKey(orgID, providerID, rawProviderKey, tenantCfg)
	if err != nil {
		return nil, "", orgProviderError(model, providerID, err)
	}
	rc.AddFinalizer(func() {
		_ = p.Close()
	})
	rc.Provider = providerID
	rc.ResolvedModel = upstreamModel
	rc.Metadata["billing_mode"] = billingBYOK
	rc.Metadata["org_provider"] = "true"
	if rc.Request != nil {
		rc.Request.Model = upstreamModel
	}
	if orgCfg.ProviderRulesOnAllEndpoints() {
		if apiErr := h.orgPolicyRefusal(rc, orgCfg, providerID, upstreamModel, p); apiErr != nil {
			return nil, "", apiErr
		}
	}
	// Dispatch entries (runNonStream, openRoutedStream) fix the fallback route
	// as their first statement before any attempt (fallback_plan.go).
	return p, upstreamModel, nil
}
