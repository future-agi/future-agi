package auth

import (
	"context"
	"errors"
	"log/slog"
	"net"
	"net/http"
	"strings"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/ipacl"
)

// Plugin implements API key authentication as a pipeline plugin.
// Priority 20: runs after IP ACL, before all identity-dependent plugins.
type Plugin struct {
	keyStore *authpkg.KeyStore
	enabled  bool
}

// New creates a new auth plugin.
func New(keyStore *authpkg.KeyStore, enabled bool) *Plugin {
	return &Plugin{
		keyStore: keyStore,
		enabled:  enabled,
	}
}

// Authenticates reports whether this pipeline authenticates against the given
// store. A scheduled replay must not dispatch into an anonymous pipeline.
func (p *Plugin) Authenticates(store *authpkg.KeyStore) bool {
	return p != nil && p.enabled && store != nil && p.keyStore == store
}

func (p *Plugin) Name() string  { return "auth" }
func (p *Plugin) Priority() int { return 20 } // After IP ACL (10), before RBAC/budget/guardrails.

// IsAccessGate marks the key checks, allowed_ips among them, as an access
// check (pipeline.AccessGate).
func (p *Plugin) IsAccessGate() bool { return true }

// ProcessRequest validates the API key from the Authorization header.
func (p *Plugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if !p.enabled {
		return pipeline.ResultContinue()
	}

	if middleware.IsLicenseAuthorized(ctx) {
		rc.Metadata["key_type"] = "internal"
		rc.Metadata["key_access_groups"] = "internal"
		if claims := middleware.GetLicenseClaims(ctx); claims != nil {
			rc.Metadata["license_id"] = claims.LicenseID
			rc.Metadata["customer_id"] = claims.CustomerID
			rc.Metadata["instance_id"] = claims.InstanceID
			rc.Metadata["auth_type"] = "license"
		}
		return pipeline.ResultContinue()
	}

	// Only an in-process scheduled replay has a bound key. Every update,
	// revocation and key sync replaces the key object, so the key now stored
	// under the bound id is compared with the bound one by identity (id,
	// organization, hash), not by pointer. For a scheduled chat replay the
	// handler usually reads the key as it is now before the pipeline runs, and
	// refuses a key that is gone, changed or inactive as not authorized, which
	// is terminal; this check then sees such a key only if it changed after
	// that. The exception is a replay that a selected inspection policy
	// inspects (input or output): the inspection preflight runs this plugin
	// before the chat handler is reached, so this check is the first to see
	// the key. A key that is gone or is no longer the bound identity gets a
	// retryable 503 here: nothing is sent, the next attempt binds anew, and
	// binding refuses a key that is still gone or changed as not authorized.
	// An inactive key gets a 401, which is terminal.
	apiKey := authpkg.ScheduledKey(ctx)
	if apiKey != nil {
		cur := p.keyStore.Get(apiKey.ID)
		if cur == nil || cur.ID != apiKey.ID || cur.KeyHash != apiKey.KeyHash ||
			cur.Metadata["org_id"] != apiKey.Metadata["org_id"] {
			return pipeline.ResultError(models.ErrServiceUnavailable("Scheduled key identity could not be confirmed; try again"))
		}
		if !cur.IsActive() {
			return pipeline.ResultError(models.ErrUnauthorized("API key is not active"))
		}
		// Identity is proven against the current key, so its current grants
		// (models, IPs, providers, tools) apply, not the snapshot bound at the
		// start of the attempt.
		apiKey = cur
	} else if rawKey := extractBearerToken(rc.Metadata["authorization"]); rawKey != "" {
		k, err := p.keyStore.AuthenticateContext(ctx, rawKey)
		if err != nil && errors.Is(err, authpkg.ErrAuthStoreUnavailable) {
			return pipeline.ResultError(&models.APIError{
				Status:     http.StatusServiceUnavailable,
				Type:       models.ErrTypeServer,
				Code:       "auth_store_unavailable",
				Message:    "Authentication store temporarily unavailable; retry shortly",
				RetryAfter: "1",
			})
		}
		apiKey = k
	}
	if apiKey == nil {
		return pipeline.ResultError(models.ErrUnauthorized(
			"Invalid or missing API key",
		))
	}

	// Check key status.
	if apiKey.Status == "revoked" {
		return pipeline.ResultError(models.ErrUnauthorized(
			"API key has been revoked",
		))
	}

	if apiKey.IsExpired() {
		return pipeline.ResultError(models.ErrUnauthorized(
			"API key has expired",
		))
	}

	if !apiKey.IsActive() {
		return pipeline.ResultError(models.ErrUnauthorized(
			"API key is not active",
		))
	}

	// Check model access.
	if rc.Model != "" && !apiKey.CanAccessModel(rc.Model) {
		return pipeline.ResultError(models.ErrForbidden(
			"API key does not have access to model: " + rc.Model,
		))
	}

	// Per-key IP restriction.
	if len(apiKey.AllowedIPs) > 0 {
		clientIP := net.ParseIP(rc.Metadata["client_ip"])
		if clientIP == nil || !ipacl.CheckIP(clientIP, apiKey.AllowedIPs) {
			return pipeline.ResultError(models.ErrForbidden(
				"API key is not authorized from this IP address",
			))
		}
	}

	// Inspection authority comes from this authenticated key, not request or
	// stored creator metadata. Direct/internal handlers also pass this seam;
	// router dispatch alone would leave those calls without a canonical binding.
	if rc.Inspection == nil {
		rc.Inspection = models.InspectionFromContext(ctx)
	}
	if rc.Inspection != nil {
		orgID := apiKey.Metadata["org_id"]
		_, boundKey := rc.Inspection.Principal()
		// Keys without an organization have no selected tenant policies. Keep
		// their existing behavior, but never let them replace a bound principal.
		if orgID != "" || boundKey != "" {
			if !rc.Inspection.BindPrincipal(orgID, apiKey.ID) {
				return pipeline.ResultError(models.ErrForbidden("Inspection principal does not match authenticated caller"))
			}
		}
	}

	// Check the routed provider ID. Internal service keys may use any routed provider.
	if rc.Provider != "" && apiKey.KeyType != "internal" && !apiKey.CanAccessProvider(rc.Provider) {
		return pipeline.ResultError(models.ErrForbidden("API key does not have access to provider: " + rc.Provider))
	}

	// Keep the list for provider choices made later in the request.
	if len(apiKey.AllowedProviders) > 0 {
		rc.Metadata["auth_allowed_providers"] = strings.Join(apiKey.AllowedProviders, ",")
	}

	// Store per-key tool restrictions for tool policy plugin.
	if len(apiKey.AllowedTools) > 0 {
		rc.Metadata["auth_allowed_tools"] = strings.Join(apiKey.AllowedTools, ",")
	}
	if len(apiKey.DeniedTools) > 0 {
		rc.Metadata["auth_denied_tools"] = strings.Join(apiKey.DeniedTools, ",")
	}

	// Populate RequestContext with key info.
	rc.Metadata["auth_key_id"] = apiKey.ID
	rc.Metadata["auth_key_name"] = apiKey.Name
	rc.Metadata["auth_key_owner"] = apiKey.Owner

	// Copy key metadata to request context.
	slog.Debug("auth plugin: key metadata",
		"key_id", apiKey.ID,
		"key_name", apiKey.Name,
		"metadata_len", len(apiKey.Metadata),
	)
	for k, v := range apiKey.Metadata {
		// The key's own type is authoritative: a stored metadata entry named
		// "type" must never become key_type, which decides the providers a
		// key may use, failover, fallback, mirroring and credits.
		if k == "type" {
			continue
		}
		rc.Metadata["key_"+k] = v
	}
	// Written after the metadata copy so no stored entry can replace it.
	rc.Metadata["key_type"] = apiKey.KeyType

	// Set user ID from key owner if not already set.
	if rc.UserID == "" {
		rc.UserID = apiKey.Owner
	}

	return pipeline.ResultContinue()
}

// ProcessResponse is a no-op for auth.
func (p *Plugin) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

func extractBearerToken(header string) string {
	if !strings.HasPrefix(header, "Bearer ") {
		return ""
	}
	return strings.TrimPrefix(header, "Bearer ")
}
