package auth

import (
	"context"
	"log/slog"
	"net"
	"net/http"
	"strings"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/ipacl"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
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
	if middleware.ApplyInternalServiceIdentity(ctx, rc) {
		// Defense in depth: routing must have chosen managed billing before
		// any later plugin can reserve or dispatch. Never a BYOK fallback.
		if rc.Metadata["billing_mode"] != models.BillingModeManaged {
			return pipeline.ResultError(&models.APIError{Status: http.StatusForbidden,
				Type: models.ErrTypePermission, Code: "billing_mode_restricted", Message: "Internal service request refused"})
		}
		return pipeline.ResultContinue()
	}

	apiKey := authpkg.DelegatedPrincipal(ctx)
	batchPrincipal := false
	scheduledPrincipal := false
	if apiKey == nil && p.keyStore != nil {
		if bkID, bkOrg, ok := authpkg.BatchKeyPrincipal(ctx); ok {
			batchPrincipal = true
			if k := p.keyStore.Get(bkID); k != nil && k.IsActive() && p.keyStore.Identity(k).OrgID == bkOrg {
				apiKey = p.keyStore.Snapshot(k)
			}
		} else if sk := authpkg.ScheduledKey(ctx); sk != nil {
			scheduledPrincipal = true
			// The job's secret may be the key's current one or, during a
			// rotation's grace period, the one it replaced (TH-14033).
			cur, honoured := p.keyStore.ScheduledKeyNow(ctx)
			if cur == nil || !honoured {
				return pipeline.ResultError(models.ErrServiceUnavailable("Scheduled key identity could not be confirmed; try again"))
			}
			if !cur.IsActive() {
				return pipeline.ResultError(models.ErrUnauthorized("API key is not active"))
			}
			apiKey = p.keyStore.Snapshot(cur)
		}
	}
	if !p.enabled && apiKey == nil && !batchPrincipal && !scheduledPrincipal {
		return pipeline.ResultContinue()
	}

	if apiKey == nil && !batchPrincipal && !scheduledPrincipal && middleware.IsLicenseAuthorized(ctx) {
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

	// Only an in-process delegated context replaces the network key lookup.
	// A key that authenticates nothing gets KeyAuth's answer
	// (middleware.ErrUnauthorizedKey): what its format shows, never whether
	// a gateway key exists, so a revoked key is answered as an unknown one.
	rawKey := ""
	secretSlot := ""
	if apiKey == nil && !batchPrincipal && p.keyStore != nil {
		rawKey = extractBearerToken(rc.Metadata["authorization"])
		if rawKey != "" {
			// Config seeds cannot bypass the first persistent conflict check.
			if p.keyStore.ConfigKeyPending(rawKey) {
				return pipeline.ResultError(&models.APIError{Status: 503,
					Type: models.ErrTypeServer, Code: "key_list_not_loaded", Message: "Waiting for the first control-plane key list"})
			}
			if p.keyStore.KeySyncPending(rawKey) {
				return pipeline.ResultError(middleware.ErrGatewayStarting())
			}
			key, err := p.keyStore.AuthenticateContext(ctx, rawKey)
			if err != nil {
				// A store that cannot answer (Redis timeout, open breaker) says
				// nothing about the key: retry, never 401 for a valid key.
				return pipeline.ResultError(&models.APIError{
					Status:     http.StatusServiceUnavailable,
					Type:       models.ErrTypeServer,
					Code:       "auth_store_unavailable",
					Message:    "Unable to verify API key state right now; please retry",
					RetryAfter: "1",
				})
			}
			apiKey = p.keyStore.Snapshot(key)
			// Which of the key's secrets authenticated: a rotated key's
			// previous secret works for its grace period (TH-14033).
			secretSlot = p.keyStore.SecretSlot(key, rawKey)
		}
	}
	if apiKey == nil {
		return pipeline.ResultError(middleware.ErrUnauthorizedKey(rawKey))
	}

	// Check key status.
	if apiKey.Status == "revoked" {
		return pipeline.ResultError(middleware.ErrUnauthorizedKey(rawKey))
	}

	// A key past its expires_at gets the unknown key's answer too, so the
	// answer never tells that the key exists.
	if apiKey.IsExpired() {
		return pipeline.ResultError(middleware.ErrUnauthorizedKey(rawKey))
	}

	if !apiKey.IsActive() {
		return pipeline.ResultError(models.ErrUnauthorized(
			"API key is not active",
		))
	}

	// The key has authenticated. Write its identity before its policy
	// checks below, so a request one of them refuses (a model the key may
	// not use, say) is still recorded against the key and its org.
	writeKeyIdentity(rc, apiKey, secretSlot)

	// Check model access: the model named and, when a routing override sent
	// the request to another model, that model too (OME-1005), so an alias
	// never widens the key's allowed_models.
	if rc.Model != "" {
		for _, model := range rc.PolicyModels() {
			if apiKey.CanAccessModel(model) {
				continue
			}
			// Non-chat endpoints can reach this check without resolveRoute's
			// eligibility verdict. Give them the same key-ACL answer.
			code, reason := eligibility.CheckKeyACL(&eligibility.Input{
				Model: model, Key: eligibility.KeyACL{AllowedModels: strings.Join(apiKey.AllowedModels, ",")},
			})
			if model != rc.Model {
				// Name the model the caller asked for, not the routed one.
				reason = "API key does not have access to model: " + rc.Model + " (it is routed to a model the key may not use)"
			}
			return pipeline.ResultError(&models.APIError{
				Status: http.StatusForbidden, Type: models.ErrTypePermission,
				Code: "model_not_permitted", Message: reason,
				Metadata: map[string]string{"reason": code},
			})
		}
	}

	// Per-key IP restriction. KeyAuth applies the same rule on every key-gated
	// path, including the routes that never run this pipeline.
	if err := ipacl.CheckKeyIP(net.ParseIP(rc.Metadata["client_ip"]), apiKey.AllowedIPs); err != nil {
		return pipeline.ResultError(err)
	}
	// Check the routed provider ID. Internal service keys may use any routed
	// provider. A provider resolved for a fallback model is checked by
	// Engine.Process through AdmitProvider instead, so a refusal moves the
	// request to a later fallback or returns the requested-model error rather
	// than naming the fallback provider.
	if rc.FallbackModel == "" && rc.Provider != "" && apiKey.KeyType != "internal" && !apiKey.CanAccessProvider(rc.Provider) {
		return pipeline.ResultError(models.ErrForbidden("API key does not have access to provider: " + rc.Provider))
	}

	// Note: provider ACL (CanAccessProvider) is not checked here because
	// the auth plugin runs before provider resolution. Provider-level access
	// control is enforced after routing resolves the provider.

	// Store allowed providers for downstream enforcement after routing.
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

	metadata := apiKey.Metadata

	// Bind the authenticated principal onto the request's inspection state so
	// key-scoped guardrail policies see a verified org/key identity rather than
	// mutable caller metadata.
	if rc.Inspection == nil {
		rc.Inspection = models.InspectionFromContext(ctx)
	}
	if rc.Inspection != nil {
		orgID := metadata["org_id"]
		_, boundKey := rc.Inspection.Principal()
		if orgID != "" || boundKey != "" {
			if !rc.Inspection.BindPrincipal(orgID, apiKey.ID) {
				return pipeline.ResultError(models.ErrForbidden("Inspection principal does not match authenticated caller"))
			}
		}
	}

	// Set user ID from key owner if not already set.
	if rc.UserID == "" {
		rc.UserID = apiKey.Owner
	}

	return pipeline.ResultContinue()
}

// writeKeyIdentity copies an authenticated key's metadata labels to the
// request context, writes the key's identity and authority after them and
// the secret slot that authenticated, then marks the request
// KeyAuthenticated.
func writeKeyIdentity(rc *models.RequestContext, apiKey *authpkg.APIKey, secretSlot string) {
	slog.Debug("auth plugin: key metadata",
		"key_id", apiKey.ID,
		"key_name", apiKey.Name,
		"metadata_len", len(apiKey.Metadata),
	)
	// The locked snapshot keeps the labels, authority and ACLs from the
	// same update; delegated principals are immutable.
	metadata := apiKey.Metadata
	for k, v := range metadata {
		// A reserved name is never a label: "type" would replace key_type, so
		// "byok" or "internal" would skip a managed key's credit check and
		// "internal" its request log; id, name and owner would read as the
		// key's identity. Authority entries are written below.
		if authpkg.IsReservedMetadataKey(k) {
			continue
		}
		rc.Metadata["key_"+k] = v
	}
	writeKeyAuthority(rc, apiKey, metadata)
	writeSecretSlot(rc, secretSlot)
	rc.Flags.KeyAuthenticated = true
}

// authorityMetadataKeys are the reserved key metadata entries the gateway
// reads as authority (org_id, user_id, access_groups, role, team, allow_policy_override, workspace_id).
var authorityMetadataKeys = authpkg.AuthorityMetadataKeys()

// writeKeyAuthority writes what the request knows about its key from the key
// itself, after the metadata labels, so no label can stand in for it. Each
// authority entry is the key's own value, or absent when the key has none:
// nothing written earlier for another key survives.
func writeKeyAuthority(rc *models.RequestContext, apiKey *authpkg.APIKey, metadata map[string]string) {
	rc.Metadata["auth_key_id"] = apiKey.ID
	rc.Metadata["auth_key_name"] = apiKey.Name
	rc.Metadata["auth_key_owner"] = apiKey.Owner
	rc.Metadata["key_type"] = apiKey.KeyType
	for _, name := range authorityMetadataKeys {
		if v, ok := metadata[name]; ok {
			rc.Metadata["key_"+name] = v
		} else {
			delete(rc.Metadata, "key_"+name)
		}
	}
	// A key's platform-set billing; only a value this build applies is written.
	if metadata["billing"] == models.BillingPlatformFunded {
		rc.Metadata[models.MetadataKeyBilling] = models.BillingPlatformFunded
	} else {
		delete(rc.Metadata, models.MetadataKeyBilling)
	}
}

// SecretSlotMetadata is the request metadata entry that records which of the
// key's secrets authenticated the request: "current", or "previous" for the
// secret a rotation replaced, during its grace period. Request Logs keep it,
// so the key's page can show when the previous secret was last used. Written
// after the labels, so no caller metadata can stand in for it.
const SecretSlotMetadata = "auth_key_slot"

func writeSecretSlot(rc *models.RequestContext, slot string) {
	if slot == "" {
		delete(rc.Metadata, SecretSlotMetadata)
		return
	}
	rc.Metadata[SecretSlotMetadata] = slot
}

// AdmitModel applies the key's model list to a model the gateway uses in place
// of the requested one, such as a primary alias, conditional route, failover
// override or model fallback (pipeline.ModelAdmission).
func (p *Plugin) AdmitModel(ctx context.Context, rc *models.RequestContext, model string) *models.APIError {
	if !p.enabled || model == "" || middleware.IsLicenseAuthorized(ctx) {
		return nil
	}
	apiKey := p.resolveKey(ctx, rc)
	if apiKey == nil || apiKey.CanAccessModel(model) {
		return nil
	}
	return models.ErrForbidden("API key does not have access to model: " + model)
}

// AdmitProvider applies the key's provider list to a provider resolved for a
// fallback model or chosen after this plugin ran (pipeline.ProviderAdmission).
// Internal service keys may use any routed provider, matching ProcessRequest.
func (p *Plugin) AdmitProvider(ctx context.Context, rc *models.RequestContext, provider string) *models.APIError {
	if !p.enabled || provider == "" || middleware.IsLicenseAuthorized(ctx) {
		return nil
	}
	apiKey := p.resolveKey(ctx, rc)
	if apiKey == nil || apiKey.KeyType == "internal" || apiKey.CanAccessProvider(provider) {
		return nil
	}
	return models.ErrForbidden("API key does not have access to provider: " + provider)
}

// resolveKey is a snapshot of the request's key as it is now: a key update
// replaces the live key's lists while a request reads them. nil when there is
// no such key.
func (p *Plugin) resolveKey(ctx context.Context, rc *models.RequestContext) *authpkg.APIKey {
	if apiKey := authpkg.DelegatedPrincipal(ctx); apiKey != nil {
		return apiKey
	}
	if p.keyStore == nil {
		return nil
	}
	if apiKey := authpkg.ScheduledKey(ctx); apiKey != nil {
		cur := p.keyStore.Snapshot(p.keyStore.Get(apiKey.ID))
		if cur == nil || cur.ID != apiKey.ID || cur.KeyHash != apiKey.KeyHash ||
			cur.Metadata["org_id"] != apiKey.Metadata["org_id"] || !cur.IsActive() {
			return nil
		}
		return cur
	}
	if id := rc.Metadata["auth_key_id"]; id != "" {
		return p.keyStore.Snapshot(p.keyStore.Get(id))
	}
	return nil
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
