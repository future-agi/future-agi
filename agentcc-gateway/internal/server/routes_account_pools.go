package server

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"errors"
	"log/slog"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type trustedAccountPoolAdminContextKey struct{}

func (s *Server) trustedAccountPoolAdminMiddleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if s.matchesAdminHeaderToken(r) {
			r = r.WithContext(context.WithValue(r.Context(), trustedAccountPoolAdminContextKey{}, true))
		}
		next.ServeHTTP(w, r)
	})
}

func hasTrustedAccountPoolAdminContext(ctx context.Context) bool {
	v, _ := ctx.Value(trustedAccountPoolAdminContextKey{}).(bool)
	return v
}

// initAccountPools initializes the encrypted multi-account provider pool engine.
func (s *Server) initAccountPools() {
	storePath := strings.TrimSpace(os.Getenv("GATEWAY_POOL_STORE_PATH"))
	if storePath == "" && s.configPath != "" {
		if wd, err := os.Getwd(); err == nil && wd != "" {
			storePath = filepath.Join(wd, "account-pools.json")
		}
	}

	// Never derive the vault master key from the admin token; fail closed in hosted/cloud production (P1-5).
	requireMasterKey := s.hosted || config.IsCloudDeployment()
	vault, err := accountpool.NewVaultFromEnvRequired(requireMasterKey)
	if err != nil {
		s.accountPoolInitErr = err
		slog.Error("failed to initialize account pool vault", "hosted", s.hosted, "error", err)
		return
	}
	store, err := accountpool.NewFileStore(storePath)
	if err != nil {
		slog.Error("failed to initialize account pool store; falling back to memory", "path", storePath, "error", err)
		store, _ = accountpool.NewFileStore("")
	}
	mgr, err := accountpool.NewManager(vault, store, nil, nil)
	if err != nil {
		s.accountPoolInitErr = err
		slog.Error("failed to initialize account pool manager", "error", err)
		return
	}
	// Evict orgProviderCache immediately on account key rotation, OAuth refresh, update, or delete (P1-2).
	mgr.SetOnAccountChanged(func(workspaceID, accountID string) {
		cacheOrg := workspaceID + ":pool:" + accountID
		if s.OrgProviderCache != nil {
			s.OrgProviderCache.Evict(cacheOrg)
		}
		if s.handlers != nil && s.handlers.orgProviderCache != nil && s.handlers.orgProviderCache != s.OrgProviderCache {
			s.handlers.orgProviderCache.Evict(cacheOrg)
		}
	})
	s.accountPoolMgr = mgr
	s.accountPoolHandler = accountpool.NewHTTPHandler(mgr, s.resolveAccountPoolCaller)
	mgr.StartModelRefreshTicker(context.Background(), 30*time.Minute)
}

// AccountPoolManager returns the server's account pool manager.
func (s *Server) AccountPoolManager() *accountpool.Manager {
	return s.accountPoolMgr
}

func (s *Server) handleAccountPoolUnavailable(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	writePoolTestError(w, http.StatusServiceUnavailable, "pool_unavailable", "Connected Accounts vault is unavailable on this gateway", nil)
}

// registerAccountPoolRoutes registers the /v1/account-pools*, /agentcc/account-pools*, and
// /-/account-pools* enterprise pooling APIs.
// /v1/account-pools* and /agentcc/account-pools* sit under KeyAuth-gated roots;
// /-/account-pools* serves server-to-server admin-token proxies (Django / Omega EE);
// every handler independently fails closed with HTTP 401 when unauthenticated (GAP-05).
func (s *Server) registerAccountPoolRoutes(router *Router) {
	prefixes := []string{"/v1/account-pools", "/agentcc/account-pools", "/-/account-pools"}
	if s.accountPoolHandler == nil {
		for _, prefix := range prefixes {
			router.Handle("GET", prefix, s.handleAccountPoolUnavailable)
			router.Handle("POST", prefix, s.handleAccountPoolUnavailable)
			router.Handle("POST", prefix+"/oauth/start", s.handleAccountPoolUnavailable)
			router.Handle("POST", prefix+"/oauth/exchange", s.handleAccountPoolUnavailable)
			router.Handle("GET", prefix+"/oauth/callback", s.handleAccountPoolUnavailable)
			router.Handle("GET", prefix+"/oauth/client-config", s.handleAccountPoolUnavailable)
			router.Handle("POST", prefix+"/oauth/client-config", s.handleAccountPoolUnavailable)
			router.Handle("POST", prefix+"/{id}/oauth/refresh", s.handleAccountPoolUnavailable)
			router.Handle("GET", prefix+"/models", s.handleAccountPoolUnavailable)
			router.Handle("POST", prefix+"/models/refresh", s.handleAccountPoolUnavailable)
			router.Handle("GET", prefix+"/health", s.handleAccountPoolUnavailable)
			router.Handle("GET", prefix+"/policy", s.handleAccountPoolUnavailable)
			router.Handle("POST", prefix+"/policy", s.handleAccountPoolUnavailable)
			router.Handle("POST", prefix+"/test", s.handleAccountPoolUnavailable)
			router.Handle("PATCH", prefix+"/{id}", s.handleAccountPoolUnavailable)
			router.Handle("DELETE", prefix+"/{id}", s.handleAccountPoolUnavailable)
		}
		return
	}
	for _, prefix := range prefixes {
		router.Handle("GET", prefix, s.accountPoolHandler.ListAccounts)
		router.Handle("POST", prefix, s.accountPoolHandler.CreateAccount)
		router.Handle("POST", prefix+"/oauth/start", s.accountPoolHandler.StartOAuth)
		router.Handle("POST", prefix+"/oauth/exchange", s.accountPoolHandler.ExchangeOAuth)
		router.Handle("GET", prefix+"/oauth/callback", s.accountPoolHandler.OAuthCallback)
		router.Handle("GET", prefix+"/oauth/client-config", s.accountPoolHandler.ListOAuthClientConfigs)
		router.Handle("POST", prefix+"/oauth/client-config", s.accountPoolHandler.SaveOAuthClientConfig)
		router.Handle("POST", prefix+"/{id}/oauth/refresh", s.accountPoolHandler.RefreshOAuth)
		router.Handle("GET", prefix+"/models", s.accountPoolHandler.ListModels)
		router.Handle("POST", prefix+"/models/refresh", s.accountPoolHandler.RefreshModels)
		router.Handle("GET", prefix+"/health", s.accountPoolHandler.Health)
		router.Handle("GET", prefix+"/policy", s.accountPoolHandler.GetPolicy)
		router.Handle("POST", prefix+"/policy", s.accountPoolHandler.UpdatePolicy)
		router.Handle("POST", prefix+"/test", s.handleAccountPoolTest)
		router.Handle("PATCH", prefix+"/{id}", s.accountPoolHandler.UpdateAccount)
		router.Handle("DELETE", prefix+"/{id}", s.accountPoolHandler.DeleteAccount)
	}
}

func isAccountPoolAdminRole(role string) bool {
	switch strings.ToLower(strings.TrimSpace(role)) {
	case "admin", "owner", "workspace_admin":
		return true
	default:
		return false
	}
}

func (s *Server) matchesAdminHeaderToken(r *http.Request) bool {
	if s == nil || s.cfg == nil || s.cfg.Admin.Token == "" {
		return false
	}
	hdr := strings.TrimSpace(r.Header.Get("X-Gateway-Admin-Token"))
	if hdr == "" {
		return false
	}
	return subtle.ConstantTimeCompare([]byte(hdr), []byte(s.cfg.Admin.Token)) == 1
}

func (s *Server) matchesAdminBearerToken(r *http.Request) bool {
	if s == nil || s.cfg == nil || s.cfg.Admin.Token == "" {
		return false
	}
	authHdr := r.Header.Get("Authorization")
	expected := "Bearer " + s.cfg.Admin.Token
	return subtle.ConstantTimeCompare([]byte(authHdr), []byte(expected)) == 1
}

// isTrustedAccountPoolProxy reports whether this request authenticated with a
// trusted internal/admin service credential that is permitted to assert an
// end-user identity via X-Account-Pool-User-Id / X-Account-Pool-Role headers.
// Ordinary tenant/customer API keys NEVER satisfy this check.
func (s *Server) isTrustedAccountPoolProxy(r *http.Request, key *auth.APIKey) bool {
	if s.matchesAdminHeaderToken(r) {
		return true
	}
	if key != nil && key.Source == "config" && key.Metadata != nil {
		if strings.EqualFold(strings.TrimSpace(key.Metadata["internal_service"]), "true") {
			return true
		}
	}
	return false
}

// resolveAccountPoolCaller extracts a verified workspace/user Caller from the
// KeyAuth-authenticated request context. Always fails closed with ErrUnauthenticated
// when no valid authenticated credential is present.
//
// Client-supplied X-Account-Pool-User-Id, X-Workspace-User-Id, and X-Account-Pool-Role
// headers are STRICTLY IGNORED for ordinary customer/tenant API keys and are honored
// ONLY for trusted internal/admin service authentication.
func (s *Server) resolveAccountPoolCaller(r *http.Request) (accountpool.Caller, error) {
	id, ok := middleware.KeyIdentity(r.Context())
	isInternal := middleware.IsInternalService(r.Context())

	if isInternal {
		workspaceID := strings.TrimSpace(id.OrgID)
		if workspaceID == "" {
			return accountpool.Caller{}, accountpool.ErrUnauthenticated
		}
		userID := strings.TrimSpace(r.Header.Get("X-Account-Pool-User-Id"))
		if userID == "" {
			userID = strings.TrimSpace(r.Header.Get("X-Workspace-User-Id"))
		}
		if userID == "" {
			userID = "internal-service"
		}
		isAdmin := isAccountPoolAdminRole(r.Header.Get("X-Account-Pool-Role"))
		return accountpool.Caller{
			WorkspaceID: workspaceID,
			UserID:      userID,
			KeyID:       id.KeyID,
			IsAdmin:     isAdmin,
		}, nil
	}

	if !ok || id.KeyID == "" {
		// Allow direct configured admin.token calls on admin-prefixed /-/account-pools*
		// (outside KeyAuth) from trusted control-plane proxies (Django / Omega EE).
		// Always fail closed if workspace/org or user identity is missing, and default
		// IsAdmin to false unless X-Account-Pool-Role explicitly grants admin/owner.
		if s.matchesAdminHeaderToken(r) || s.matchesAdminBearerToken(r) {
			workspaceID := strings.TrimSpace(r.Header.Get("X-Account-Pool-Workspace-Id"))
			if workspaceID == "" {
				workspaceID = strings.TrimSpace(r.Header.Get("X-Org-Id"))
			}
			if workspaceID == "" {
				workspaceID = strings.TrimSpace(r.Header.Get("X-Workspace-Id"))
			}
			userID := strings.TrimSpace(r.Header.Get("X-Account-Pool-User-Id"))
			if userID == "" {
				userID = strings.TrimSpace(r.Header.Get("X-Workspace-User-Id"))
			}
			if workspaceID == "" || userID == "" {
				return accountpool.Caller{}, accountpool.ErrUnauthenticated
			}
			isAdmin := isAccountPoolAdminRole(r.Header.Get("X-Account-Pool-Role"))
			return accountpool.Caller{
				WorkspaceID: workspaceID,
				UserID:      userID,
				KeyID:       "admin-service",
				IsAdmin:     isAdmin,
			}, nil
		}
		return accountpool.Caller{}, accountpool.ErrUnauthenticated
	}

	if s.keyStore == nil {
		return accountpool.Caller{}, accountpool.ErrUnauthenticated
	}
	key := s.keyStore.Snapshot(s.keyStore.Get(id.KeyID))
	if key == nil || !key.IsActive() {
		return accountpool.Caller{}, accountpool.ErrUnauthenticated
	}

	workspaceID := strings.TrimSpace(id.OrgID)
	if workspaceID == "" && key.Metadata != nil {
		workspaceID = strings.TrimSpace(key.Metadata["workspace_id"])
		if workspaceID == "" {
			workspaceID = strings.TrimSpace(key.Metadata["org_id"])
		}
	}
	if workspaceID == "" {
		workspaceID = "ws:" + key.ID
	}

	var userID string
	var isAdmin bool

	if s.isTrustedAccountPoolProxy(r, key) {
		// Trusted server-to-server proxy (admin token or operator-configured internal_service key)
		// may assert verified workspace/org scoping, end-user identity, and role via headers (P0-4).
		if hWS := strings.TrimSpace(r.Header.Get("X-Account-Pool-Workspace-Id")); hWS != "" {
			workspaceID = hWS
		} else if hOrg := strings.TrimSpace(r.Header.Get("X-Org-Id")); hOrg != "" {
			workspaceID = hOrg
		} else if hWS := strings.TrimSpace(r.Header.Get("X-Workspace-Id")); hWS != "" {
			workspaceID = hWS
		}
		userID = strings.TrimSpace(r.Header.Get("X-Account-Pool-User-Id"))
		if userID == "" {
			userID = strings.TrimSpace(r.Header.Get("X-Workspace-User-Id"))
		}
		if roleHdr := strings.TrimSpace(r.Header.Get("X-Account-Pool-Role")); roleHdr != "" {
			isAdmin = isAccountPoolAdminRole(roleHdr)
		} else if userID != "" {
			// Least privilege: proxied end-user calls without an explicit role header are non-admin.
			isAdmin = false
		} else if s.matchesAdminHeaderToken(r) {
			isAdmin = true
		} else if key.Metadata != nil {
			isAdmin = isAccountPoolAdminRole(key.Metadata["role"])
		}
	} else {
		// Normal customer/tenant API key: NEVER trust client-supplied identity, workspace, or role headers,
		// and NEVER trust unreserved metadata (is_admin is reserved and ignored; P0-1).
		if key.Metadata != nil {
			isAdmin = isAccountPoolAdminRole(key.Metadata["role"])
		}
	}

	if userID == "" && key.Metadata != nil {
		userID = strings.TrimSpace(key.Metadata["user_id"])
	}
	// Never fall back to editable display label key.Owner for personal account identity.
	if userID == "" {
		userID = key.ID
	}

	return accountpool.Caller{
		WorkspaceID: workspaceID,
		UserID:      userID,
		KeyID:       key.ID,
		IsAdmin:     isAdmin,
	}, nil
}

// SetAccountPoolManager attaches the account pool manager to Handlers for model discovery and upstream selection.
func (h *Handlers) SetAccountPoolManager(mgr *accountpool.Manager, resolver accountpool.CallerResolver) {
	h.accountPoolMgr = mgr
	h.accountPoolCaller = resolver
}

// mergeAccountPoolModels merges caller-accessible pooled models into a /v1/models list without duplicates.
func (h *Handlers) mergeAccountPoolModels(r *http.Request, existing []models.EnrichedModelObject) []models.EnrichedModelObject {
	if h.accountPoolMgr == nil || h.accountPoolCaller == nil {
		return existing
	}
	caller, err := h.accountPoolCaller(r)
	if err != nil || !caller.Valid() {
		return existing
	}
	pooled, err := h.accountPoolMgr.ListPoolModels(caller)
	if err != nil || len(pooled) == 0 {
		return existing
	}
	seen := make(map[string]bool, len(existing))
	for _, m := range existing {
		seen[m.ID] = true
	}
	db := h.ModelDB()
	for _, pm := range pooled {
		if pm.ID == "" || seen[pm.ID] {
			continue
		}
		seen[pm.ID] = true
		em := models.EnrichedModelObject{
			ID:      pm.ID,
			Object:  "model",
			OwnedBy: pm.Provider,
		}
		if db != nil {
			if info, ok := db.Get(pm.ID); ok {
				enrichModelObject(&em, info)
			}
		}
		existing = append(existing, em)
	}
	return existing
}

// resolveAccountPoolProvider selects a caller-accessible pooled account for model and returns a cached provider.
func (h *Handlers) resolveAccountPoolProvider(ctx context.Context, rc *models.RequestContext, orgID, model string) (providers.Provider, string, bool) {
	p, upstream, ok, _ := h.resolveAccountPoolProviderWithErr(ctx, rc, orgID, model)
	return p, upstream, ok
}

// resolveAccountPoolProviderWithErr selects a caller-accessible pooled account for model.
// When all matching pooled accounts are exhausted/rate-limited and the workspace policy
// disables FallbackToBYOK, it returns a 429 APIError so the caller does not silently fall
// back to BYOK / Credits.
func (h *Handlers) resolveAccountPoolProviderWithErr(ctx context.Context, rc *models.RequestContext, orgID, model string) (providers.Provider, string, bool, error) {
	if h.accountPoolMgr == nil || h.orgProviderCache == nil || model == "" {
		return nil, "", false, nil
	}
	// Never hijack internal service or managed-only inference calls into BYOK account pools (P1-3).
	if middleware.IsInternalService(ctx) {
		return nil, "", false, nil
	}
	if rc != nil && rc.Billing.ModeRestriction == models.BillingModeManaged {
		return nil, "", false, nil
	}
	if rc != nil && rc.Metadata != nil && strings.EqualFold(strings.TrimSpace(rc.Metadata["key_type"]), "internal") {
		return nil, "", false, nil
	}

	id, ok := middleware.KeyIdentity(ctx)
	if !ok || id.KeyID == "" {
		return nil, "", false, nil
	}

	var key *auth.APIKey
	if h.keyStore != nil {
		key = h.keyStore.Snapshot(h.keyStore.Get(id.KeyID))
		if key == nil || !key.IsActive() {
			return nil, "", false, nil
		}
	}

	trustedProxy := hasTrustedAccountPoolAdminContext(ctx) ||
		(key != nil && key.Source == "config" && key.Metadata != nil &&
			strings.EqualFold(strings.TrimSpace(key.Metadata["internal_service"]), "true"))

	workspaceID := strings.TrimSpace(orgID)
	if workspaceID == "" {
		workspaceID = strings.TrimSpace(id.OrgID)
	}
	if workspaceID == "" && key != nil && key.Metadata != nil {
		workspaceID = strings.TrimSpace(key.Metadata["workspace_id"])
		if workspaceID == "" {
			workspaceID = strings.TrimSpace(key.Metadata["org_id"])
		}
	}
	if workspaceID == "" {
		workspaceID = "ws:" + id.KeyID
	}

	// Derive UserID strictly from trusted proxy headers (authenticated internal/admin callers only)
	// or verified key identity (never caller-settable rc.Metadata["user_id"]; P0-4).
	userID := ""
	if trustedProxy && rc != nil && rc.RequestHeaders != nil {
		if hWS := strings.TrimSpace(rc.RequestHeaders.Get("X-Account-Pool-Workspace-Id")); hWS != "" {
			workspaceID = hWS
		} else if hWS := strings.TrimSpace(rc.RequestHeaders.Get("X-Workspace-Id")); hWS != "" {
			workspaceID = hWS
		}
		userID = strings.TrimSpace(rc.RequestHeaders.Get("X-Account-Pool-User-Id"))
		if userID == "" {
			userID = strings.TrimSpace(rc.RequestHeaders.Get("X-Workspace-User-Id"))
		}
	}
	if userID == "" && rc != nil && rc.Metadata != nil {
		userID = strings.TrimSpace(rc.Metadata["key_user_id"])
	}
	if userID == "" && key != nil {
		if key.Metadata != nil {
			userID = strings.TrimSpace(key.Metadata["user_id"])
		}
	}
	// Never fall back to editable display label key.Owner for personal account identity.
	if userID == "" {
		userID = id.KeyID
	}

	caller := accountpool.Caller{
		WorkspaceID: workspaceID,
		UserID:      userID,
		KeyID:       id.KeyID,
	}
	sel, err := h.accountPoolMgr.Select(ctx, caller, accountpool.SelectRequest{
		Model: model,
	})
	if err != nil || sel == nil || sel.Account == nil {
		if errors.Is(err, accountpool.ErrNoEligibleAccount) {
			policy := h.accountPoolMgr.GetPolicy(workspaceID)
			if !policy.FallbackToBYOK && h.accountPoolMgr.HasMatchingAccount(caller, model) {
				return nil, "", false, &models.APIError{
					Status:  http.StatusTooManyRequests,
					Type:    models.ErrTypeRateLimit,
					Code:    "account_pool_exhausted",
					Message: "All connected accounts for this model are currently rate-limited or cooling down, and BYOK/Credits fallback is disabled.",
				}
			}
		}
		return nil, "", false, nil
	}
	secret := sel.Credentials.ActiveSecret()
	if secret == "" {
		return nil, "", false, nil
	}

	var p providers.Provider
	if accountpool.IsCodexOAuthAccount(sel.Account, sel.Credentials) {
		chatgptAcctID := sel.Account.ChatGPTAccountID
		if chatgptAcctID == "" {
			chatgptAcctID = sel.Credentials.ChatGPTAccountID
		}
		p = accountpool.NewCodexUpstreamProvider(secret, chatgptAcctID, sel.Account.BaseURL, nil)
	} else {
		tcfg := &tenant.ProviderConfig{
			Enabled: true,
			APIKey:  secret,
			BaseURL: sel.Account.BaseURL,
			Models:  sel.Account.Models,
		}
		cacheOrg := poolProviderCacheOrg(workspaceID, sel.Account.ID, secret)
		p, err = h.orgProviderCache.GetOrCreateWithTenantConfig(cacheOrg, sel.Account.Provider, secret, tcfg)
		if err != nil || p == nil {
			return nil, "", false, nil
		}
	}

	upstreamModel := model
	if _, suffix, hasPrefix := strings.Cut(model, "/"); hasPrefix && strings.EqualFold(sel.Account.Provider, strings.SplitN(model, "/", 2)[0]) {
		upstreamModel = suffix
	}
	if rc != nil {
		rc.Provider = sel.Account.Provider
		if rc.Metadata == nil {
			rc.Metadata = make(map[string]string)
		}
		rc.Metadata["billing_mode"] = billingBYOK
		rc.Metadata["account_pool_id"] = sel.Account.ID
		rc.Metadata["account_pool_scope"] = string(sel.Account.Scope)
		if rc.Request != nil {
			rc.Request.Model = upstreamModel
		}
	}
	return p, upstreamModel, true, nil
}

// poolProviderCacheOrg builds a provider cache key that binds the account ID AND a
// short SHA-256 fingerprint of the active secret so an in-flight request using an old
// credential can never re-cache a stale provider after rotation. Prefix eviction on
// workspaceID+":pool:"+accountID still invalidates all credential versions.
func poolProviderCacheOrg(workspaceID, accountID, secret string) string {
	sum := sha256.Sum256([]byte(secret))
	return workspaceID + ":pool:" + accountID + ":" + hex.EncodeToString(sum[:8])
}
