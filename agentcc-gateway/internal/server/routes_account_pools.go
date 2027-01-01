package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/routing"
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
func (s *Server) initAccountPools(redisClient *redisstate.Client) {
	// Never derive the vault master key from the admin token; fail closed in hosted/cloud production (P1-5).
	requireDurable := s.hosted || config.IsCloudDeployment()
	storePath := strings.TrimSpace(os.Getenv("GATEWAY_POOL_STORE_PATH"))
	if storePath == "" && !requireDurable && s.configPath != "" {
		if wd, err := os.Getwd(); err == nil && wd != "" {
			storePath = filepath.Join(wd, "account-pools.json")
		}
	}
	vault, err := accountpool.NewVaultFromEnvRequired(requireDurable)
	if err != nil {
		s.accountPoolInitErr = err
		slog.Error("failed to initialize account pool vault", "hosted", s.hosted, "error", err)
		return
	}

	var store accountpool.Store
	switch {
	case redisClient != nil && redisClient.Redis() != nil:
		prefix := "agentcc:"
		if s.cfg != nil && strings.TrimSpace(s.cfg.Redis.Prefix) != "" {
			prefix = s.cfg.Redis.Prefix
		}
		store, err = accountpool.NewRedisStore(redisClient.Redis(), prefix+"accountpool:")
		if err != nil {
			s.accountPoolInitErr = err
			slog.Error("failed to initialize redis account pool store", "error", err)
			return
		}
	case storePath != "":
		store, err = accountpool.NewFileStore(storePath)
		if err != nil {
			if requireDurable {
				s.accountPoolInitErr = errors.Join(accountpool.ErrDurableStoreRequired, err)
				slog.Error("failed to initialize durable file account pool store", "path", storePath, "error", err)
				return
			}
			slog.Error("failed to initialize account pool store; falling back to memory", "path", storePath, "error", err)
			store, _ = accountpool.NewFileStore("")
		}
	default:
		if requireDurable {
			s.accountPoolInitErr = accountpool.ErrDurableStoreRequired
			slog.Error("connected accounts requires Redis or GATEWAY_POOL_STORE_PATH in hosted/cloud deployments", "hosted", s.hosted)
			return
		}
		store, _ = accountpool.NewFileStore("")
	}

	mgr, err := accountpool.NewManager(vault, store, nil, nil)
	if err != nil {
		s.accountPoolInitErr = err
		slog.Error("failed to initialize account pool manager", "error", err)
		return
	}
	// Evict orgProviderCache and copilotPoolCache immediately on account key rotation, OAuth refresh, update, or delete (P1-2).
	copilotCache := newCopilotPoolCache()
	s.copilotPoolCache = copilotCache
	mgr.SetOnAccountChanged(func(workspaceID, accountID string) {
		cacheOrg := workspaceID + ":pool:" + accountID
		if s.OrgProviderCache != nil {
			s.OrgProviderCache.Evict(cacheOrg)
		}
		if s.handlers != nil && s.handlers.orgProviderCache != nil && s.handlers.orgProviderCache != s.OrgProviderCache {
			s.handlers.orgProviderCache.Evict(cacheOrg)
		}
		copilotCache.EvictPrefix(cacheOrg)
	})
	s.accountPoolMgr = mgr
	s.accountPoolHandler = accountpool.NewHTTPHandler(mgr, s.resolveAccountPoolCaller)
	s.accountPoolHandler.SetTrustedAdminCheck(func(r *http.Request) bool {
		return hasTrustedAccountPoolAdminContext(r.Context())
	})
	s.accountPoolTestLimiter = newPoolTestRateLimiter()
	if cpURL, cpTok := s.controlPlaneAccountPoolEndpoint(); cpURL != "" && cpTok != "" {
		mgr.SetOnCredentialsRefreshed(func(workspaceID, accountID string, mat accountpool.CredentialMaterial) {
			go mirrorAccountWithRetries(cpURL, cpTok, workspaceID, accountID, func(try int) map[string]any {
				if try > 0 {
					// The token can have been renewed again since.
					latest, ok := mgr.LatestCredentials(workspaceID, accountID)
					if !ok {
						return nil
					}
					mat = latest
				}
				return map[string]any{"credentials": mat}
			})
		})
		mgr.SetOnModelsDiscovered(func(workspaceID, accountID string, discovered []string) {
			go func() {
				if mirrorAccountWithRetries(cpURL, cpTok, workspaceID, accountID, func(int) map[string]any {
					return map[string]any{"models": map[string]any{"discovered_models": discovered, "models_verified": true}}
				}) {
					mgr.ConfirmModelsMirrored(accountID, discovered)
				}
			}()
		})
		go func() {
			ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
			defer cancel()
			nPol, nAcc, rehydErr := RehydrateAccountPoolFromControlPlane(ctx, mgr, cpURL, cpTok, nil)
			if rehydErr != nil {
				slog.Warn("account pool startup rehydration failed", "error", rehydErr)
			} else if nPol > 0 || nAcc > 0 {
				slog.Info("account pool rehydrated from control plane", "policies", nPol, "accounts", nAcc)
			}
		}()
	}
	mgr.StartModelRefreshTicker(context.Background(), accountRefreshInterval(os.Getenv("AGENTCC_POOL_MODEL_REFRESH_INTERVAL")))
}

// minAccountRefreshInterval keeps a mistyped interval from hammering providers.
const minAccountRefreshInterval = 5 * time.Minute

// accountRefreshInterval reads how often the models and the usage of a connected
// account are read again, such as "45m". 0 turns that off.
func accountRefreshInterval(raw string) time.Duration {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return accountpool.DefaultModelRefreshInterval
	}
	d, err := time.ParseDuration(raw)
	switch {
	case err != nil || d < 0:
		slog.Warn("AGENTCC_POOL_MODEL_REFRESH_INTERVAL is not a duration such as 45m; using the default", "default", accountpool.DefaultModelRefreshInterval)
		return accountpool.DefaultModelRefreshInterval
	case d > 0 && d < minAccountRefreshInterval:
		slog.Warn("AGENTCC_POOL_MODEL_REFRESH_INTERVAL is too short; using the minimum", "minimum", minAccountRefreshInterval)
		return minAccountRefreshInterval
	}
	return d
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
			router.Handle("PUT", prefix+"/oauth/client-config", s.handleAccountPoolUnavailable)
			if prefix == "/-/account-pools" {
				router.Handle("DELETE", prefix+"/oauth/client-config/{provider}", s.handleAccountPoolUnavailable)
				router.Handle("POST", prefix+"/restore", s.handleAccountPoolUnavailable)
				router.Handle("POST", prefix+"/{id}/limit-reset/consume", s.handleAccountPoolUnavailable)
			}
			router.Handle("GET", prefix+"/{id}/limit-reset", s.handleAccountPoolUnavailable)
			router.Handle("POST", prefix+"/{id}/refresh", s.handleAccountPoolUnavailable)
			router.Handle("POST", prefix+"/{id}/oauth/refresh", s.handleAccountPoolUnavailable)
			router.Handle("GET", prefix+"/models", s.handleAccountPoolUnavailable)
			router.Handle("POST", prefix+"/models/refresh", s.handleAccountPoolUnavailable)
			router.Handle("GET", prefix+"/health", s.handleAccountPoolUnavailable)
			router.Handle("GET", prefix+"/policy", s.handleAccountPoolUnavailable)
			router.Handle("POST", prefix+"/policy", s.handleAccountPoolUnavailable)
			router.Handle("PUT", prefix+"/policy", s.handleAccountPoolUnavailable)
			router.Handle("GET", prefix+"/{id}/usage", s.handleAccountPoolUnavailable)
			router.Handle("POST", prefix+"/{id}/usage/refresh", s.handleAccountPoolUnavailable)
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
		router.Handle("PUT", prefix+"/oauth/client-config", s.accountPoolHandler.SaveOAuthClientConfig)
		if prefix == "/-/account-pools" {
			router.Handle("DELETE", prefix+"/oauth/client-config/{provider}", s.accountPoolHandler.DeleteOAuthClientConfig)
			router.Handle("POST", prefix+"/restore", s.accountPoolHandler.RestoreAccount)
			// Only here: the control plane checks who asks, and an API key must not use up a reset.
			router.Handle("POST", prefix+"/{id}/limit-reset/consume", s.accountPoolHandler.ConsumeLimitReset)
		}
		router.Handle("GET", prefix+"/{id}/limit-reset", s.accountPoolHandler.GetLimitReset)
		router.Handle("POST", prefix+"/{id}/refresh", s.accountPoolHandler.RefreshAccount)
		router.Handle("POST", prefix+"/{id}/oauth/refresh", s.accountPoolHandler.RefreshOAuth)
		router.Handle("GET", prefix+"/models", s.accountPoolHandler.ListModels)
		router.Handle("POST", prefix+"/models/refresh", s.accountPoolHandler.RefreshModels)
		router.Handle("GET", prefix+"/health", s.accountPoolHandler.Health)
		router.Handle("GET", prefix+"/policy", s.accountPoolHandler.GetPolicy)
		router.Handle("POST", prefix+"/policy", s.accountPoolHandler.UpdatePolicy)
		router.Handle("PUT", prefix+"/policy", s.accountPoolHandler.UpdatePolicy)
		router.Handle("GET", prefix+"/{id}/usage", s.accountPoolHandler.GetUsage)
		router.Handle("POST", prefix+"/{id}/usage/refresh", s.accountPoolHandler.RefreshUsage)
		router.Handle("POST", prefix+"/test", s.handleAccountPoolTest)
		router.Handle("PATCH", prefix+"/{id}", s.accountPoolHandler.UpdateAccount)
		router.Handle("DELETE", prefix+"/{id}", s.accountPoolHandler.DeleteAccount)
	}
}

// isAccountPoolAdminRole reports whether role manages an organization's
// account pool: an organization Admin or Owner. A pool belongs to the
// organization, so a workspace role such as "workspace_admin" (an
// organization Member) is not one.
func isAccountPoolAdminRole(role string) bool {
	switch strings.ToLower(strings.TrimSpace(role)) {
	case "admin", "owner":
		return true
	default:
		return false
	}
}

func (s *Server) matchesAdminHeaderToken(r *http.Request) bool {
	if s == nil {
		return false
	}
	cfg := s.currentConfig()
	if cfg == nil || cfg.Admin.Token == "" {
		return false
	}
	hdr := strings.TrimSpace(r.Header.Get("X-Gateway-Admin-Token"))
	if hdr == "" {
		return false
	}
	if subtle.ConstantTimeCompare([]byte(hdr), []byte(cfg.Admin.Token)) == 1 {
		return true
	}
	if cfg.Admin.PreviousToken != "" && subtle.ConstantTimeCompare([]byte(hdr), []byte(cfg.Admin.PreviousToken)) == 1 {
		return true
	}
	return false
}

func (s *Server) matchesAdminBearerToken(r *http.Request) bool {
	if s == nil {
		return false
	}
	_, ok := s.matchAdminBearer(r.Header.Get("Authorization"))
	return ok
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

// mergeAccountPoolModels merges caller-accessible pooled models permitted by key into a /v1/models list without duplicates.
func (h *Handlers) mergeAccountPoolModels(r *http.Request, existing []models.EnrichedModelObject, key *auth.APIKey) []models.EnrichedModelObject {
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
		if pm.ID == "" || !keyAllowsProvider(key, pm.Provider) {
			continue
		}
		displayID, allowed := resolveAllowedModelID(key, pm.Provider, pm.ID)
		if !allowed || seen[displayID] {
			continue
		}
		seen[displayID] = true
		em := models.EnrichedModelObject{
			ID:          displayID,
			Object:      "model",
			OwnedBy:     pm.Provider,
			BillingMode: billingBYOS,
			AccountPool: true,
		}
		if db != nil {
			if info, ok := db.Get(pm.ID); ok {
				enrichModelObject(&em, info)
			}
			enrichStatedFreePricing(&em, db, pm.ID, pm.Provider, "")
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
// When no matching pooled account can take the request and the workspace policy
// disables FallbackToBYOK, it returns why (accountHoldError), so the caller does not silently fall
// back to BYOK / Credits. With fallback on it returns an accountsRestingError.
func (h *Handlers) resolveAccountPoolProviderWithErr(ctx context.Context, rc *models.RequestContext, orgID, model string) (providers.Provider, string, bool, error) {
	return h.resolveAccountPoolProviderExcluding(ctx, rc, orgID, model, nil, nil)
}

// resolveAccountPoolProviderExcluding is resolveAccountPoolProviderWithErr
// without the accounts in excludeIDs and, when allowed is set, those it reports
// false for.
func (h *Handlers) resolveAccountPoolProviderExcluding(ctx context.Context, rc *models.RequestContext, orgID, model string, excludeIDs map[string]bool, allowed func(*accountpool.SelectedAccount) bool) (providers.Provider, string, bool, error) {
	if h.accountPoolMgr == nil || h.orgProviderCache == nil || model == "" {
		return nil, "", false, nil
	}
	// Never hijack internal service or managed-only inference calls into BYOK account pools (P1-3).
	if rc != nil && rc.Billing.ModeRestriction == models.BillingModeManaged {
		return nil, "", false, nil
	}
	// The one exception is a call that the control plane makes for a person: it proves
	// itself with the admin token and names the person, whose accounts it may use. A
	// delegated call acts as the person its verified grant names, never as one that a
	// header names.
	forPerson := auth.DelegatedPrincipal(ctx) == nil && hasTrustedAccountPoolAdminContext(ctx) &&
		rc != nil && rc.RequestHeaders != nil && strings.TrimSpace(rc.RequestHeaders.Get("X-Account-Pool-User-Id")) != ""
	internal := middleware.IsInternalService(ctx) ||
		rc != nil && rc.Metadata != nil && strings.EqualFold(strings.TrimSpace(rc.Metadata["key_type"]), "internal")
	if internal && !forPerson {
		return nil, "", false, nil
	}

	id, ok := middleware.KeyIdentity(ctx)
	if !ok || id.KeyID == "" {
		return nil, "", false, nil
	}

	key := h.accountPoolKey(ctx, id.KeyID)
	if (key == nil && h.keyStore != nil && !forPerson) || (key != nil && !key.IsActive()) {
		return nil, "", false, nil
	}

	trustedProxy := forPerson || auth.DelegatedPrincipal(ctx) == nil && (hasTrustedAccountPoolAdminContext(ctx) ||
		(key != nil && key.Source == "config" && key.Metadata != nil &&
			strings.EqualFold(strings.TrimSpace(key.Metadata["internal_service"]), "true")))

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
	if workspaceID == "" && !forPerson {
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
	if workspaceID == "" {
		return nil, "", false, nil // the control plane did not say whose workspace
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
	return h.selectAccountPoolProvider(ctx, rc, caller, model, excludeIDs, allowed)
}

// accountPoolKey is the key that ctx's request was admitted with: the principal
// of a verified delegated call, which no key store holds, else a snapshot of
// the stored key keyID. nil when there is none.
func (h *Handlers) accountPoolKey(ctx context.Context, keyID string) *auth.APIKey {
	if key := auth.DelegatedPrincipal(ctx); key != nil {
		return key
	}
	if h.keyStore == nil {
		return nil
	}
	return h.keyStore.Snapshot(h.keyStore.Get(keyID))
}

// codeAccountPoolExhausted is the code of a 429 for a model whose connected
// accounts are all resting or at a cap.
const codeAccountPoolExhausted = "account_pool_exhausted"

// accountsRestingError is a selection that found only resting accounts while the
// pool may fall back. The caller tries every other provider first and gives
// answer only when none serves the model (resolveProviderOrgFirst).
type accountsRestingError struct{ answer *models.APIError }

func (e *accountsRestingError) Error() string { return e.answer.Error() }
func (e *accountsRestingError) Unwrap() error { return e.answer }

// accountHoldError is the answer for a model whose connected accounts are all
// held, when nothing else serves it. nil when the caller has none.
func accountHoldError(hold accountpool.AccountHold) *models.APIError {
	switch hold.Reason {
	case accountpool.HoldNotAllowed:
		return errKeyNoAllowedProvider()
	case accountpool.HoldReauth:
		// The code of the account's own live 401, without a provider status: this
		// request made no call.
		return &models.APIError{
			Status:   http.StatusBadGateway,
			Type:     models.ErrTypeUpstream,
			Code:     codeProviderAuthFailed,
			Message:  fmt.Sprintf("Your connected %q OAuth account needs a new sign-in. Re-authenticate it on the Connected Accounts page; your gateway API key is valid.", hold.Provider),
			Metadata: map[string]any{"provider": hold.Provider, "error_class": routing.ClientClassProviderAuth},
		}
	case accountpool.HoldCapped:
		// As a used-up budget: no Retry-After, because a person can raise the cap.
		return &models.APIError{
			Status: http.StatusTooManyRequests,
			Type:   models.ErrTypeInsufficientQuota,
			Code:   codeAccountPoolExhausted,
			Message: fmt.Sprintf("The connected account for this model has reached its %s, which resets at %s. Raise the cap on the Connected Accounts page or wait for the reset.",
				hold.Cap, hold.ResetsAt.Format("2006-01-02 15:04 UTC")),
		}
	case accountpool.HoldResting:
		message := "All connected accounts for this model are currently rate-limited or cooling down. Retry after the time in the Retry-After header."
		if hold.Wait <= 0 {
			message = "The connected accounts for this model have no room right now. Retry shortly."
		}
		return &models.APIError{
			Status:        http.StatusTooManyRequests,
			Type:          models.ErrTypeRateLimit,
			Code:          codeAccountPoolExhausted,
			Message:       message,
			RetryAfterSec: max(1, int(math.Ceil(hold.Wait.Seconds()))),
		}
	}
	return nil
}

func (h *Handlers) selectAccountPoolProvider(ctx context.Context, rc *models.RequestContext, caller accountpool.Caller, model string, excludeIDs map[string]bool, allowed func(*accountpool.SelectedAccount) bool) (providers.Provider, string, bool, error) {
	if !h.accountPoolMgr.HasWorkspaceAccounts(caller.WorkspaceID) {
		return nil, "", false, nil
	}
	selReq := accountpool.SelectRequest{
		Model:      model,
		ExcludeIDs: excludeIDs,
		Allowed:    allowed,
		Peek:       rc != nil && rc.Flags.AdmissionDryRun != nil,
	}
	if rc != nil && rc.Request != nil {
		selReq.SystemPrompt, selReq.Tools, selReq.OpeningMessages = extractAccountPoolPrefixSignals(rc.Request)
	}
	// A cap counts recorded use only: calls in flight do not hold it, so selReq names no estimate.
	// A failover re-selection replaces the previous account: drop its reservation first.
	h.releaseAccountPoolReservation(rc)
	sel, err := h.accountPoolMgr.Select(ctx, caller, selReq)
	if err != nil || sel == nil || sel.Account == nil {
		if errors.Is(err, accountpool.ErrNoEligibleAccount) {
			var key *auth.APIKey
			if id, ok := middleware.KeyIdentity(ctx); ok {
				key = h.accountPoolKey(ctx, id.KeyID)
			}
			hold := h.accountPoolMgr.Hold(caller, model, func(provider string) bool { return keyAllowsProvider(key, provider) })
			if answer := accountHoldError(hold); answer != nil {
				if !h.accountPoolMgr.GetPolicy(caller.WorkspaceID).FallbackToBYOK {
					// Nothing past here reads the key's model list.
					if rc != nil {
						if restricted := keyModelRestriction(rc, rc.Model); restricted != nil {
							return nil, "", false, restricted
						}
					}
					return nil, "", false, answer
				}
				// Waiting frees no other hold, so those stay the answer for a model nothing serves.
				if hold.Reason >= accountpool.HoldCapped {
					if rc != nil {
						if restricted := keyModelRestriction(rc, rc.Model); restricted != nil {
							return nil, "", false, restricted
						}
					}
					return nil, "", false, &accountsRestingError{answer: answer}
				}
			}
		}
		return nil, "", false, nil
	}
	reserved := true
	defer func() {
		// Any path below that does not hand the account to the request releases its reservation.
		if reserved {
			h.accountPoolMgr.Quota().Release(sel.ReservationID)
		}
	}()
	secret := sel.Credentials.ActiveSecret()
	if secret == "" {
		return nil, "", false, nil
	}

	p, err := buildAccountPoolProviderWithOptions(h.orgProviderCache, h.copilotPoolCache, caller.WorkspaceID, sel, secret, h.allowConfigBaseURLForOAuth)
	if err != nil || p == nil {
		return nil, "", false, nil
	}

	upstreamModel := accountUpstreamModel(sel.Account.Provider, model)
	if rc != nil {
		rc.Provider = sel.Account.Provider
		if rc.Metadata == nil {
			rc.Metadata = make(map[string]string)
		}
		rc.Metadata["billing_mode"] = billingBYOK
		rc.Metadata["account_pool_id"] = sel.Account.ID
		rc.Metadata["account_pool_scope"] = string(sel.Account.Scope)
		rc.Metadata["account_pool_workspace_id"] = caller.WorkspaceID
		rc.Metadata[metaAccountPoolModel] = sel.ModelKey
		if sel.ReservationID != "" {
			rc.Metadata[accountPoolReservationKey] = sel.ReservationID
			reserved = false
		}
		if rc.Request != nil {
			rc.Request.Model = upstreamModel
		}
	}
	return p, upstreamModel, true, nil
}

// accountUpstreamModel is model as an account of provider is sent it, without
// that provider's prefix. OpenRouter names every model "<author>/<model>" and
// is itself the author of its routers, so "openrouter/auto" keeps the prefix.
func accountUpstreamModel(provider, model string) string {
	if prefix, suffix, ok := strings.Cut(model, "/"); ok && strings.EqualFold(provider, prefix) {
		model = suffix
	}
	if strings.EqualFold(provider, "openrouter") && !strings.Contains(model, "/") {
		return "openrouter/" + model
	}
	return model
}

// accountPoolReservationKey holds the request's connected-account quota reservation id.
const accountPoolReservationKey = "account_pool_reservation_id"

// metaAccountPoolModel holds the asked model's key on the connected account, which a rate limit rests.
const metaAccountPoolModel = "account_pool_model"

// metaAccountPoolWait is how many seconds after an account's 429 the caller's next call can be served.
const metaAccountPoolWait = "account_pool_wait"

// maxUnreportedAccountPoolTokens is the most tokens an answer without usage counts. The estimate
// takes the output limit its caller asks for, and the account's counter must not overflow.
const maxUnreportedAccountPoolTokens = int64(1) << 40

// estimateUnreportedAccountPoolUsage is what an answer of a connected account that does not report
// its usage counts against the account's caps: the counted prompt tokens plus the requested output
// limit (max_completion_tokens, max_tokens, or native GenAI maxOutputTokens), or
// accountPoolFallbackOutputCap when no output limit is set, and their price. It is taken once the
// call has ended, so that calls in flight hold nothing of a cap.
func (h *Handlers) estimateUnreportedAccountPoolUsage(rc *models.RequestContext) (int64, float64) {
	req := rc.Request
	if req == nil && rc.PassThrough != nil {
		req, _ = rc.PassThrough.ChatRequest(context.Background())
	}
	if req == nil {
		return 0, 0
	}
	model := rc.ResolvedModel
	if model == "" {
		model = rc.Model
	}
	if model == "" {
		model = rc.Metadata[metaAccountPoolModel]
	}
	prompt := max(billing.EstimateInputTokens(req), 0)
	output := 0
	_, noChatAnswer := rc.PassThrough.(interface{ NoChatAnswer() })
	noOutputAction := rc.Request == nil && (noChatAnswer || rc.EndpointType == "genai_embed")
	if !noOutputAction {
		if m := req.MaxCompletionTokens; m != nil && *m > 0 {
			output = *m
		} else if m := req.MaxTokens; m != nil && *m > 0 {
			output = *m
		} else {
			output = h.accountPoolFallbackOutputCap(rc, model)
		}
	}
	output = int(min(int64(output), maxUnreportedAccountPoolTokens))
	usd := 0.0
	if db := h.ModelDB(); db != nil {
		calc, ok := db.CalculateCost(model, prompt, output, modeldb.CostOptions{})
		if !ok && rc.Model != "" && rc.Model != model {
			calc, ok = db.CalculateCost(rc.Model, prompt, output, modeldb.CostOptions{})
		}
		if ok && calc > 0 && !math.IsNaN(calc) && !math.IsInf(calc, 0) {
			usd = calc
		}
	}
	return min(int64(prompt)+int64(output), maxUnreportedAccountPoolTokens), usd
}

// accountPoolFallbackOutputCap returns the output counted for a request without max_tokens or
// maxOutputTokens: the model's output cap, at most managed.reserve_default_output_tokens, as
// credit holds do (billing.DefaultMaxOut). Counting the whole model cap (128,000 tokens on some
// models) would use up the account's caps with a few short answers.
func (h *Handlers) accountPoolFallbackOutputCap(rc *models.RequestContext, model string) int {
	modelOut := h.modelMaxOutput(rc.Provider, model)
	if modelOut <= 0 && rc.Model != "" && rc.Model != model {
		modelOut = h.modelMaxOutput(rc.Provider, rc.Model)
	}
	return billing.DefaultMaxOut(modelOut, h.reserveDefaultOutputTokens)
}

// releaseAccountPoolReservation drops the request's outstanding quota reservation, if any. An
// async job on a shared store may run on another replica than the one that made it.
func (h *Handlers) releaseAccountPoolReservation(rc *models.RequestContext) {
	if h == nil || h.accountPoolMgr == nil || rc == nil || rc.Metadata == nil {
		return
	}
	if id := rc.Metadata[accountPoolReservationKey]; id != "" {
		delete(rc.Metadata, accountPoolReservationKey)
		h.accountPoolMgr.Quota().ReleaseFor(rc.Metadata["account_pool_id"], id)
	}
}

// extractAccountPoolPrefixSignals pulls stable prompt-prefix inputs (system
// prompt, tool names, the first message after it) so ManagedPromptCaching sticky
// account affinity operates on real production inference traffic (Truth F3).
// Only the first message is there from a chat's first turn on: with a later one,
// the second turn would look like another chat and could change accounts.
func extractAccountPoolPrefixSignals(req *models.ChatCompletionRequest) (systemPrompt string, tools []string, opening []string) {
	if req == nil {
		return "", nil, nil
	}
	var sysParts []string
	for _, m := range req.Messages {
		role := strings.ToLower(strings.TrimSpace(m.Role))
		text := poolTestMessageText(m.Content)
		if role == "system" || role == "developer" {
			if text != "" {
				sysParts = append(sysParts, text)
			}
		} else if len(opening) == 0 {
			if text == "" {
				text = textlessContentKey(m.Content)
			}
			opening = append(opening, role+":"+text)
		}
	}
	if len(req.Tools) > 0 {
		tools = make([]string, 0, len(req.Tools))
		for _, t := range req.Tools {
			if name := t.OwnName(); name != "" {
				tools = append(tools, name)
			}
		}
	}
	return strings.Join(sysParts, "\n"), tools, opening
}

// textlessContentKey is the same on every turn for content without text, such as
// an image alone, and "" for no content. Cache markers are left out: clients move
// them to the newest message.
func textlessContentKey(content json.RawMessage) string {
	var parts []map[string]json.RawMessage
	if json.Unmarshal(content, &parts) != nil || len(parts) == 0 {
		return ""
	}
	for _, part := range parts {
		delete(part, "cache_control")
	}
	key, _ := json.Marshal(parts)
	return string(key)
}

// isRetryableAccountPoolError reports whether err represents a provider 429/529/503
// outcome that should trigger immediate cooldown and pooled account failover.
func isRetryableAccountPoolError(err error) (int, http.Header, bool) {
	if err == nil || models.IsGatewayRateLimit(err) {
		return 0, nil, false
	}
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr == nil {
		return 0, nil, false
	}
	status := apiErr.UpstreamStatus
	if status == 0 {
		status = apiErr.Status
	}
	if status != http.StatusTooManyRequests && status != 529 && status != http.StatusServiceUnavailable {
		return status, nil, false
	}
	var hdrs http.Header
	if apiErr.RetryAfter != "" {
		hdrs = http.Header{"Retry-After": {apiErr.RetryAfter}}
	} else if apiErr.RetryAfterSec > 0 {
		hdrs = http.Header{"Retry-After": {strconv.Itoa(apiErr.RetryAfterSec)}}
	}
	return status, hdrs, true
}

// failoverAccountPoolAttempt observes a retryable 429/529/503 on the failed
// pooled account (setting cooldown, unless the gateway itself refused the
// call, and incrementing failover counters; neither for an account that was
// not called) and selects the next healthy eligible pooled account for in-request failover.
// An account is skipped when the eligibility rules under orgCfg, the config the
// request runs with, or the plugins that judge the provider refuse it. The rules
// judge the account's own instance: the gateway's or the organization's provider
// of the same name may be of another type.
func (h *Handlers) failoverAccountPoolAttempt(ctx context.Context, rc *models.RequestContext, orgID string, orgCfg *tenant.OrgConfig, model string, excludeIDs map[string]bool, failedErr error) (providers.Provider, bool) {
	if h == nil || h.accountPoolMgr == nil || rc == nil || rc.Metadata == nil {
		return nil, false
	}
	failedAcctID := strings.TrimSpace(rc.Metadata["account_pool_id"])
	if failedAcctID == "" {
		return nil, false
	}
	status, hdrs, retryable := isRetryableAccountPoolError(failedErr)
	if !retryable {
		return nil, false
	}
	// An attempt that was never sent comes back with the error of the account
	// called before it, which says nothing about this one.
	if own, known := accountPoolOutcomeOwner(rc, failedAcctID); own || !known {
		if !h.isAccountPoolGatewayError(failedErr) {
			h.accountPoolMgr.Quota().ObserveResponse(failedAcctID, accountpool.RestingModel(rc.Metadata[metaAccountPoolModel], failedErr), status, hdrs)
		}
		h.accountPoolMgr.RecordFailover(strings.TrimSpace(rc.Metadata["account_pool_workspace_id"]), failedAcctID)
	}
	excludeIDs[failedAcctID] = true

	// Re-resolve next eligible pooled account (with failedAcctID now excluded).
	nextProv, _, ok, selErr := h.resolveAccountPoolProviderExcluding(ctx, rc, orgID, model, excludeIDs, func(next *accountpool.SelectedAccount) bool {
		p, err := buildAccountPoolProviderWithOptions(h.orgProviderCache, h.copilotPoolCache, next.Account.WorkspaceID, next, next.Credentials.ActiveSecret(), h.allowConfigBaseURLForOAuth)
		if err != nil {
			return false
		}
		provider := next.Account.Provider
		return h.judge(rc, orgCfg, provider, accountUpstreamModel(provider, model), rc.Model, false, p).OK &&
			h.engine.AdmitProvider(ctx, rc, provider) == nil
	})
	if selErr != nil || !ok || nextProv == nil {
		return nil, false
	}
	nextID := strings.TrimSpace(rc.Metadata["account_pool_id"])
	if nextID == "" || excludeIDs[nextID] {
		return nil, false
	}
	return nextProv, true
}

// copilotPoolCache caches *accountpool.CopilotUpstreamProvider instances per
// pooled account credential version so short-lived Copilot session tokens are
// reused across requests instead of re-exchanging on every call.
type copilotPoolCache struct {
	mu      sync.RWMutex
	entries map[string]*accountpool.CopilotUpstreamProvider
}

func newCopilotPoolCache() *copilotPoolCache {
	return &copilotPoolCache{
		entries: make(map[string]*accountpool.CopilotUpstreamProvider),
	}
}

func (c *copilotPoolCache) GetOrCreate(cacheKey, token string, scopes []string) *accountpool.CopilotUpstreamProvider {
	if c == nil {
		return accountpool.NewCopilotUpstreamProvider(token, scopes, "", "", nil)
	}
	c.mu.RLock()
	if existing, ok := c.entries[cacheKey]; ok {
		c.mu.RUnlock()
		return existing
	}
	c.mu.RUnlock()

	c.mu.Lock()
	defer c.mu.Unlock()
	if existing, ok := c.entries[cacheKey]; ok {
		return existing
	}
	p := accountpool.NewCopilotUpstreamProvider(token, scopes, "", "", nil)
	c.entries[cacheKey] = p
	return p
}

func (c *copilotPoolCache) EvictPrefix(prefix string) {
	if c == nil || prefix == "" {
		return
	}
	colonPrefix := prefix
	if !strings.HasSuffix(colonPrefix, ":") {
		colonPrefix += ":"
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	for k, p := range c.entries {
		if k == prefix || strings.HasPrefix(k, colonPrefix) {
			if err := p.Close(); err != nil {
				slog.Warn("failed to close cached copilot provider", "cache_key", k, "error", err)
			}
			delete(c.entries, k)
		}
	}
}

func (c *copilotPoolCache) CloseAll() {
	if c == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	for k, p := range c.entries {
		if err := p.Close(); err != nil {
			slog.Warn("failed to close cached copilot provider", "cache_key", k, "error", err)
		}
		delete(c.entries, k)
	}
}

// defaultAccountPoolOAuthTimeoutSeconds keeps pooled OAuth streams (e.g.
// Claude Opus or Gemini reasoning models) from cutting off at 60 s when the
// operator did not configure a provider-specific timeout in config.yaml.
const defaultAccountPoolOAuthTimeoutSeconds = 300

// usesOAuthSpecificBaseURL reports whether the provider's OAuth endpoint differs
// from its API-key endpoint and must override any config.yaml base_url.
func usesOAuthSpecificBaseURL(acct *accountpool.Account) bool {
	if acct == nil {
		return false
	}
	for _, raw := range []string{acct.Provider, acct.OAuthProvider} {
		switch strings.ToLower(strings.TrimSpace(raw)) {
		case "xai", "xai-oauth", "grok",
			"kimi", "kimi-oauth", "moonshot",
			"qwen", "qwen-oauth", "dashscope", "alibaba":
			return true
		}
	}
	return false
}

func buildAccountPoolTenantConfig(sel *accountpool.SelectedAccount, secret string) (*tenant.ProviderConfig, error) {
	return buildAccountPoolTenantConfigWithOptions(sel, secret, false)
}

func buildAccountPoolTenantConfigWithOptions(sel *accountpool.SelectedAccount, secret string, allowConfigBaseURL bool) (*tenant.ProviderConfig, error) {
	if sel == nil || sel.Account == nil || secret == "" {
		return nil, accountpool.ErrNoEligibleAccount
	}
	if !accountpool.IsOAuthAuthType(sel.Account.AuthType) {
		if sel.Account.BaseURL != "" && !accountpool.IsAllowedProviderBaseURL(sel.Account.Provider, sel.Account.AuthType, sel.Account.OAuthProvider, sel.Account.BaseURL) {
			return nil, errors.New("disallowed provider base_url")
		}
		return &tenant.ProviderConfig{
			Enabled: true,
			APIKey:  secret,
			BaseURL: sel.Account.BaseURL,
			Models:  sel.Account.Models,
		}, nil
	}
	if sel.Account.BaseURL != "" && !usesOAuthSpecificBaseURL(sel.Account) &&
		!accountpool.IsAllowedProviderBaseURL(sel.Account.Provider, sel.Account.AuthType, sel.Account.OAuthProvider, sel.Account.BaseURL) {
		return nil, errors.New("disallowed provider base_url")
	}
	inf := accountpool.ResolveOAuthInferenceConfig(sel.Account, sel.Credentials)
	baseURL := inf.BaseURL
	if allowConfigBaseURL && sel.Account.BaseURL == "" {
		baseURL = ""
	}
	return &tenant.ProviderConfig{
		Enabled:     true,
		APIKey:      secret,
		BaseURL:     baseURL,
		APIFormat:   inf.APIFormat,
		Headers:     inf.Headers,
		Models:      sel.Account.Models,
		OAuthBearer: inf.OAuthBearer,
	}, nil
}

// buildAccountPoolProvider builds (or reuses) the upstream provider client for
// a selected pooled account across Codex, GitHub Copilot, and standard OAuth providers.
func buildAccountPoolProvider(orgCache *providers.OrgProviderCache, copilotCache *copilotPoolCache, workspaceID string, sel *accountpool.SelectedAccount, secret string) (providers.Provider, error) {
	return buildAccountPoolProviderWithOptions(orgCache, copilotCache, workspaceID, sel, secret, false)
}

func buildAccountPoolProviderWithOptions(orgCache *providers.OrgProviderCache, copilotCache *copilotPoolCache, workspaceID string, sel *accountpool.SelectedAccount, secret string, allowConfigBaseURL bool) (providers.Provider, error) {
	if sel == nil || sel.Account == nil || secret == "" {
		return nil, accountpool.ErrNoEligibleAccount
	}
	if accountpool.IsCodexOAuthAccount(sel.Account, sel.Credentials) {
		chatgptAcctID := sel.Account.ChatGPTAccountID
		if chatgptAcctID == "" {
			chatgptAcctID = sel.Credentials.ChatGPTAccountID
		}
		// Never forward OAuth tokens to a custom base_url; always pin Codex to official DefaultCodexResponsesURL.
		return accountpool.NewCodexUpstreamProvider(secret, chatgptAcctID, "", nil), nil
	}
	cacheOrg := poolProviderCacheOrg(workspaceID, sel.Account.ID, secret)
	if accountpool.IsGitHubCopilotOAuthAccount(sel.Account, sel.Credentials) {
		return copilotCache.GetOrCreate(cacheOrg, secret, sel.Account.OAuthScopes), nil
	}
	if orgCache == nil {
		return nil, errors.New("provider cache unavailable")
	}
	tcfg, err := buildAccountPoolTenantConfigWithOptions(sel, secret, allowConfigBaseURL)
	if err != nil {
		return nil, err
	}
	// Preserve operator default_timeout when configured in config.yaml; when unset,
	// default pooled OAuth accounts to 300s so long streams are not cut off at 60s.
	if accountpool.IsOAuthAuthType(sel.Account.AuthType) && tcfg.Timeout == 0 && orgCache.BaseDefaultTimeout(sel.Account.Provider) <= 0 {
		tcfg.Timeout = defaultAccountPoolOAuthTimeoutSeconds
	}
	p, err := orgCache.GetOrCreateWithTenantConfig(cacheOrg, sel.Account.Provider, secret, tcfg)
	if err != nil {
		return nil, err
	}
	if p == nil {
		return nil, errors.New("provider unavailable")
	}
	return p, nil
}

// poolProviderCacheOrg builds a provider cache key that binds the account ID AND a
// short SHA-256 fingerprint of the active secret so an in-flight request using an old
// credential can never re-cache a stale provider after rotation. Prefix eviction on
// workspaceID+":pool:"+accountID still invalidates all credential versions.
func poolProviderCacheOrg(workspaceID, accountID, secret string) string {
	sum := sha256.Sum256([]byte(secret))
	return workspaceID + ":pool:" + accountID + ":" + hex.EncodeToString(sum[:8])
}

// metaAccountPoolAttempt names the metadata key that says whose credential
// the latest upstream attempt of a request routed to a pooled account used:
// the pooled account's ID when the attempt was sent through that account's
// own provider instance, "" when it was sent through any other provider.
// It is absent until an attempt names its provider instance.
const metaAccountPoolAttempt = "account_pool_attempt"

// isAccountPoolInstance reports whether p is a provider instance that
// selectAccountPoolProvider builds for pooled account accountID of
// workspaceID: a Codex upstream (built only when a pooled Codex OAuth account
// is selected, which also sets the account the request names), or the org
// provider cache's instance keyed by poolProviderCacheOrg, whose ID ends in
// "_org_<workspace>:pool:<account>:<16 hex digits>".
func isAccountPoolInstance(p any, workspaceID, accountID string) bool {
	if p == nil || accountID == "" {
		return false
	}
	if _, ok := p.(*accountpool.CodexUpstreamProvider); ok {
		return true
	}
	if _, ok := p.(*accountpool.CopilotUpstreamProvider); ok {
		return true
	}
	named, ok := p.(interface{ ID() string })
	if !ok {
		return false
	}
	id := named.ID()
	marker := "_org_" + workspaceID + ":pool:" + accountID + ":"
	i := strings.LastIndex(id, marker)
	if i <= 0 {
		return false
	}
	fingerprint := id[i+len(marker):]
	if len(fingerprint) != 16 {
		return false
	}
	_, err := hex.DecodeString(fingerprint)
	return err == nil
}

// noteAccountPoolAttempt records on rc, for a request routed to a pooled
// account, whose credential the attempt being sent uses
// (metaAccountPoolAttempt). selected is the attempt's provider instance; an
// attempt sent without one leaves no note, so its outcome is attributed to
// neither side.
func noteAccountPoolAttempt(rc *models.RequestContext, selected ...providers.Provider) {
	if rc == nil || rc.Metadata == nil {
		return
	}
	accountID := strings.TrimSpace(rc.Metadata["account_pool_id"])
	if accountID == "" {
		return
	}
	if len(selected) == 0 || selected[0] == nil {
		rc.DeleteMetadata(metaAccountPoolAttempt)
		return
	}
	workspaceID := strings.TrimSpace(rc.Metadata["account_pool_workspace_id"])
	if isAccountPoolInstance(selected[0], workspaceID, accountID) {
		rc.SetMetadata(metaAccountPoolAttempt, accountID)
		return
	}
	rc.SetMetadata(metaAccountPoolAttempt, "")
}

// accountPoolOutcomeOwner reports whether rc's latest upstream call was made
// with pooled account accountID (own), and whether that is known at all
// (known). The latest attempt's note (noteAccountPoolAttempt) decides; with
// no note, the instance that answered (rc.ServedBy) decides. Model fallback
// and failover hops never resolve to a pooled account, so a hop sent after
// the pooled account's attempt leaves a note that is not this account's.
func accountPoolOutcomeOwner(rc *models.RequestContext, accountID string) (own, known bool) {
	if rc == nil || rc.Metadata == nil || accountID == "" {
		return false, false
	}
	if noted, ok := rc.Metadata[metaAccountPoolAttempt]; ok {
		return noted == accountID, true
	}
	if rc.ServedBy != nil {
		workspaceID := strings.TrimSpace(rc.Metadata["account_pool_workspace_id"])
		return isAccountPoolInstance(rc.ServedBy, workspaceID, accountID), true
	}
	return false, false
}

// nextCallServed reports whether something else would take rc's request if it
// came again now, while the account's model rests: it asks the resolver and the
// rules that the next call meets, on a copy, without a call or a hold.
func (h *Handlers) nextCallServed(ctx context.Context, rc *models.RequestContext) bool {
	next := rc.CloneRequest()
	defer next.Release()
	next.Flags.AdmissionDryRun = &models.AdmissionDryRun{}
	for _, key := range []string{accountPoolReservationKey, "account_pool_id", "billing_mode"} {
		delete(next.Metadata, key)
	}
	orgID, orgCfg := h.resolveOrgConfig(next)
	p, upstream, err := h.resolveProviderOrgFirst(ctx, next, orgID, orgCfg, next.Model)
	return err == nil && p != nil && h.judge(next, orgCfg, next.Provider, upstream, next.Model, false, p).OK &&
		h.engine.AdmitProvider(ctx, next, next.Provider) == nil
}

// markAccountPoolReauth flags pooled account accountID reauth_required after
// an upstream 401, only when own says the 401 came from that account's own
// upstream call (accountPoolOutcomeOwner). A 401 that cannot be tied to the
// account leaves it as it is.
func (h *Handlers) markAccountPoolReauth(accountID string, own bool) {
	if !own {
		return
	}
	h.accountPoolMgr.MarkReauthRequired(accountID, true)
}

// isAccountPoolGatewayError reports whether err is the gateway's own, not the
// pooled account's: a rate limit, a busy or open-circuit provider, a budget or
// a guardrail. The gateway's timeout for a call it sent is the account's.
func (h *Handlers) isAccountPoolGatewayError(err error) bool {
	if models.IsGatewayRateLimit(err) || h.isProviderRateLimitErr(err) || models.IsProviderBusy(err) ||
		routing.DispatchRejection(err) != nil {
		return true
	}
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr == nil || apiErr.ProviderStatus != 0 || apiErr.UpstreamStatus != 0 {
		return false
	}
	return apiErr.IsLocalAdmission() || apiErr.Refusal != nil || models.IsGatewayCode(apiErr.Code) ||
		apiErr.Type == models.ErrTypeGuardrail || apiErr.Code == models.CodeGuardrailUnavailable
}

// recordAccountPoolOutcome feeds real inference traffic outcomes (tokens used,
// estimated/settled USD cost, and HTTP 429/5xx cooldowns) back into the
// Connected Accounts QuotaTracker so daily_token_cap, monthly_usd_cap, and
// 429/5xx cooldowns are actively enforced on live traffic (F3).
func (h *Handlers) recordAccountPoolOutcome(ctx context.Context, rc *models.RequestContext, err error) {
	h.recordAccountPoolStatusOutcome(ctx, rc, 0, err)
}

func (h *Handlers) recordAccountPoolStatusOutcome(ctx context.Context, rc *models.RequestContext, explicitStatus int, err error) {
	if h == nil || h.accountPoolMgr == nil || rc == nil || rc.Metadata == nil {
		return
	}
	// The reservation is settled below by recording the actual usage, or an estimate when the
	// answer has none; it is released on every path (success after the usage is recorded, error,
	// cache hit, dry run).
	defer h.releaseAccountPoolReservation(rc)
	if rc.Flags.AdmissionDryRun != nil || rc.Flags.CacheHit {
		return
	}
	accountID := strings.TrimSpace(rc.Metadata["account_pool_id"])
	if accountID == "" {
		return
	}
	if rc.Metadata["account_pool_recorded"] == "true" {
		return
	}
	if err == nil && len(rc.Errors) > 0 {
		err = rc.Errors[len(rc.Errors)-1]
	}
	// An error the account did not cause must never cool it down or mark the
	// pool recorded: the gateway refused the call or withheld its answer, or
	// the caller ended the request before the account answered.
	if err != nil {
		// The caller's deadline bounds each attempt's context, not ctx.
		bounded, release := withRequestDeadline(ctx, rc)
		defer release()
		if models.NotDispatched(ctx) || h.isAccountPoolGatewayError(err) || models.CallEndedByCaller(bounded, err) || models.NotTheProviders(err) {
			return
		}
	}
	rc.Metadata["account_pool_recorded"] = "true"

	// Only the pooled account's own upstream call speaks for it. When the
	// latest call went to another provider (a model fallback or failover hop
	// tried after the pooled account), its status, cooldown and usage are
	// never recorded on this account. reauth_required is set only on positive
	// proof that the 401 came from this account's own call.
	own, known := accountPoolOutcomeOwner(rc, accountID)
	if known && !own {
		return
	}

	if err != nil {
		status := explicitStatus
		var hdrs http.Header
		if snap := rc.SnapshotUpstreamHeaders(); len(snap) > 0 {
			hdrs = snap
		}
		var apiErr *models.APIError
		if errors.As(err, &apiErr) && apiErr != nil {
			if status == 0 {
				if apiErr.UpstreamStatus > 0 {
					status = apiErr.UpstreamStatus
				} else {
					status = apiErr.Status
				}
			}
			if len(apiErr.UpstreamHeaders) > 0 {
				if hdrs == nil {
					hdrs = make(http.Header, len(apiErr.UpstreamHeaders))
				}
				for k, vals := range apiErr.UpstreamHeaders {
					hdrs[k] = append([]string(nil), vals...)
				}
			}
			if apiErr.RetryAfter != "" {
				if hdrs == nil {
					hdrs = make(http.Header)
				}
				hdrs.Set("Retry-After", apiErr.RetryAfter)
			} else if apiErr.RetryAfterSec > 0 {
				if hdrs == nil {
					hdrs = make(http.Header)
				}
				hdrs.Set("Retry-After", strconv.Itoa(apiErr.RetryAfterSec))
			}
		}
		if hdrs == nil {
			hdrs = make(http.Header)
		}
		if status > 0 {
			h.accountPoolMgr.Quota().ObserveResponse(accountID, accountpool.RestingModel(rc.Metadata[metaAccountPoolModel], err), status, hdrs)
			if status == http.StatusUnauthorized {
				h.markAccountPoolReauth(accountID, own)
			}
			if status == http.StatusTooManyRequests {
				// The next call is served by something else, or it is told how long the account
				// rests: this one is told the same.
				wait := time.Second
				if !h.nextCallServed(ctx, rc) {
					wait = time.Until(h.accountPoolMgr.Quota().RestUntil(accountID, accountpool.RestingModel(rc.Metadata[metaAccountPoolModel], err)))
				}
				if wait > 0 {
					rc.Metadata[metaAccountPoolWait] = strconv.Itoa(int(math.Ceil(wait.Seconds())))
				}
			}
		}
		return
	}

	if explicitStatus >= 400 {
		hdrs := rc.SnapshotUpstreamHeaders()
		if hdrs == nil {
			hdrs = make(http.Header)
		}
		h.accountPoolMgr.Quota().ObserveResponse(accountID, rc.Metadata[metaAccountPoolModel], explicitStatus, hdrs)
		if explicitStatus == http.StatusUnauthorized {
			h.markAccountPoolReauth(accountID, own)
		}
		return
	}

	// 0 is a success with no status of its own.
	observedStatus := explicitStatus
	if observedStatus == 0 {
		observedStatus = http.StatusOK
	}
	hdrs := rc.SnapshotUpstreamHeaders()
	if hdrs == nil {
		hdrs = make(http.Header)
	}
	h.accountPoolMgr.Quota().ObserveResponse(accountID, rc.Metadata[metaAccountPoolModel], observedStatus, hdrs)

	if rc.Response == nil || rc.Response.Usage == nil {
		h.settleAccountPoolEstimate(rc, explicitStatus, 0)
		return
	}
	u := rc.Response.Usage
	u.ParseDetails()
	totalTokens := int64(u.TotalTokens)
	if totalTokens <= 0 {
		totalTokens = int64(u.PromptTokens + u.CompletionTokens)
	}
	usd := 0.0
	if costStr := strings.TrimSpace(rc.Metadata["cost"]); costStr != "" {
		if parsed, parseErr := parseCost(costStr); parseErr == nil && parsed > 0 {
			usd = parsed
		}
	}
	if usd <= 0 && u.Cost != nil && *u.Cost > 0 {
		usd = *u.Cost
	}
	if usd <= 0 {
		if db := h.ModelDB(); db != nil {
			modelName := rc.ResolvedModel
			if modelName == "" {
				modelName = rc.Model
			}
			// Priced at the request's start, as the cost plugin prices it.
			at := rc.StartTime
			if at.IsZero() {
				at = modeldb.Now()
			}
			if calc, ok := db.CalculateProviderCostAt(modelName, "", "", u.PromptTokens, u.CompletionTokens, modeldb.CostOptions{}, at); ok && calc > 0 {
				usd = calc
			} else if rc.Model != "" && rc.Model != modelName {
				if calc, ok := db.CalculateProviderCostAt(rc.Model, "", "", u.PromptTokens, u.CompletionTokens, modeldb.CostOptions{}, at); ok && calc > 0 {
					usd = calc
				}
			}
		}
	}
	// A usage object without tokens says as little about them as none does.
	if totalTokens <= 0 && h.settleAccountPoolEstimate(rc, explicitStatus, usd) {
		return
	}
	h.accountPoolMgr.RecordUsage(accountID, accountpool.CacheUsage{
		PromptTokens:     int64(u.PromptTokens),
		CacheReadTokens:  int64(u.PromptDetails.CachedTokens),
		CacheWriteTokens: int64(u.PromptDetails.CacheWriteTokens),
		TotalTokens:      totalTokens,
		USDUsed:          usd,
	})
}

// settleAccountPoolEstimate counts an estimate against the account's caps as used, for an answer
// of the account that does not say how many tokens it used: what rc reserved, or, as selection
// reserves none, estimateUnreportedAccountPoolUsage. usd is the cost when that is known, else 0
// and the estimated cost counts. It reports whether it settled the reservation: not for a status
// outside 2xx (0 is a success with no status of its own), a request that a plugin answered before
// any call, a token count, which uses no quota, or an account without caps, which has no
// reservation.
func (h *Handlers) settleAccountPoolEstimate(rc *models.RequestContext, status int, usd float64) bool {
	if status != 0 && (status < http.StatusOK || status >= http.StatusMultipleChoices) {
		return false
	}
	if rc.Flags.ShortCircuited || rc.EndpointType == "genai_count_tokens" {
		return false
	}
	quota := h.accountPoolMgr.Quota()
	id := rc.Metadata[accountPoolReservationKey]
	tokens, reservedUSD, ok := quota.ReservationEstimate(id)
	if !ok {
		return false
	}
	if tokens <= 0 && reservedUSD <= 0 {
		tokens, reservedUSD = h.estimateUnreportedAccountPoolUsage(rc)
	}
	if usd <= 0 {
		usd = reservedUSD
	}
	quota.Settle(id, tokens, usd)
	return true
}

func (s *Server) controlPlaneAccountPoolEndpoint() (string, string) {
	var base, tok string
	if s.cfg != nil {
		base = strings.TrimSpace(s.cfg.ControlPlane.URL)
		tok = strings.TrimSpace(s.cfg.ControlPlane.AdminToken)
	}
	if base == "" {
		base = strings.TrimSpace(os.Getenv("AGENTCC_CONTROL_PLANE_URL"))
	}
	if tok == "" {
		tok = strings.TrimSpace(os.Getenv("AGENTCC_CONTROL_PLANE_TOKEN"))
	}
	if tok == "" {
		tok = strings.TrimSpace(os.Getenv("AGENTCC_ADMIN_TOKEN"))
	}
	return strings.TrimRight(base, "/"), tok
}

type controlPlanePoolPolicyExport struct {
	WorkspaceID          string  `json:"workspace_id"`
	FallbackToBYOK       bool    `json:"fallback_to_byok"`
	Strategy             string  `json:"strategy"`
	DefaultStrategy      string  `json:"default_strategy"`
	ManagedPromptCaching *bool   `json:"managed_prompt_caching"`
	SoftBalanceCapPct    float64 `json:"soft_balance_cap_pct"`
	StickyAffinityTTLSec int     `json:"sticky_affinity_ttl_sec"`
}

type controlPlanePoolStateResponse struct {
	Policies []controlPlanePoolPolicyExport `json:"policies"`
	Accounts []struct {
		WorkspaceID string                              `json:"workspace_id"`
		OwnerUserID string                              `json:"owner_user_id"`
		Account     accountpool.RehydrateAccountPayload `json:"account"`
	} `json:"accounts"`
}

const (
	rehydrateMaxAttempts    = 3
	rehydrateInitialBackoff = 100 * time.Millisecond
)

func rehydrateAccountPoolOnce(
	ctx context.Context,
	controlPlaneURL string,
	adminToken string,
	httpClient *http.Client,
) (controlPlanePoolStateResponse, bool, error) {
	var payload controlPlanePoolStateResponse
	req, err := http.NewRequestWithContext(
		ctx,
		http.MethodGet,
		strings.TrimRight(controlPlaneURL, "/")+"/agentcc/account-pools/internal/state/",
		nil,
	)
	if err != nil {
		return payload, false, err
	}
	req.Header.Set("X-Agentcc-Admin-Token", adminToken)
	req.Header.Set("Accept", "application/json")
	resp, err := httpClient.Do(req)
	if err != nil {
		return payload, true, err
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		retryable := resp.StatusCode >= 500 || resp.StatusCode == http.StatusTooManyRequests
		return payload, retryable, errors.New("control plane state returned status " + strconv.Itoa(resp.StatusCode))
	}
	if err := answer.Decode(resp.Body, 16<<20, &payload); err != nil {
		return payload, false, err
	}
	return payload, false, nil
}

// RehydrateAccountPoolFromControlPlane fetches persisted pool policies and mirrored
// OAuth accounts from Django at startup with bounded retry/backoff so policy settings
// and OAuth accounts survive a Redis/file store wipe without waiting for an admin UI visit.
func RehydrateAccountPoolFromControlPlane(
	ctx context.Context,
	mgr *accountpool.Manager,
	controlPlaneURL string,
	adminToken string,
	httpClient *http.Client,
) (int, int, error) {
	if mgr == nil || strings.TrimSpace(controlPlaneURL) == "" || strings.TrimSpace(adminToken) == "" {
		return 0, 0, nil
	}
	if httpClient == nil {
		httpClient = &http.Client{Timeout: 3 * time.Second}
	}

	var (
		payload controlPlanePoolStateResponse
		err     error
	)
	backoff := rehydrateInitialBackoff
	for attempt := 1; attempt <= rehydrateMaxAttempts; attempt++ {
		var retryable bool
		payload, retryable, err = rehydrateAccountPoolOnce(ctx, controlPlaneURL, adminToken, httpClient)
		if err == nil || !retryable || attempt == rehydrateMaxAttempts {
			break
		}
		timer := time.NewTimer(backoff)
		select {
		case <-ctx.Done():
			timer.Stop()
			return 0, 0, ctx.Err()
		case <-timer.C:
		}
		backoff *= 2
	}
	if err != nil {
		return 0, 0, err
	}

	def := accountpool.DefaultPoolPolicy()
	nPolicies := 0
	for _, pol := range payload.Policies {
		if strings.TrimSpace(pol.WorkspaceID) == "" {
			continue
		}
		strategy := strings.TrimSpace(pol.Strategy)
		if strategy == "" {
			strategy = strings.TrimSpace(pol.DefaultStrategy)
		}
		managedPromptCaching := def.ManagedPromptCaching
		if pol.ManagedPromptCaching != nil {
			managedPromptCaching = *pol.ManagedPromptCaching
		}
		if err := mgr.RehydratePolicy(pol.WorkspaceID, accountpool.PoolPolicy{
			FallbackToBYOK:       pol.FallbackToBYOK,
			Strategy:             accountpool.Strategy(strategy),
			ManagedPromptCaching: managedPromptCaching,
			SoftBalanceCapPct:    pol.SoftBalanceCapPct,
			StickyAffinityTTLSec: pol.StickyAffinityTTLSec,
		}); err == nil {
			nPolicies++
		}
	}
	nAccounts := 0
	for _, item := range payload.Accounts {
		if err := mgr.RehydrateAccount(item.WorkspaceID, item.OwnerUserID, item.Account); err == nil {
			nAccounts++
		}
	}
	return nPolicies, nAccounts, nil
}

// accountMirrorRetries are the waits before the control plane is sent a part of
// an account again. It can answer that it has no such account when a connection
// is so new that it has not saved it yet.
var accountMirrorRetries = []time.Duration{2 * time.Second, 10 * time.Second, time.Minute}

// oldControlPlaneOnce logs once that the control plane does not take models yet.
var oldControlPlaneOnce sync.Once

// mirrorAccountWithRetries sends the part of an account that load gives for each
// try to the control plane, and reports whether it was saved. A nil part ends it.
func mirrorAccountWithRetries(controlPlaneURL, adminToken, workspaceID, accountID string, load func(try int) map[string]any) bool {
	for try := 0; ; try++ {
		part := load(try)
		if part == nil {
			return false
		}
		part["workspace_id"], part["account_id"] = workspaceID, accountID
		saved, again := mirrorAccountToControlPlane(controlPlaneURL, adminToken, accountID, part)
		if saved || !again || try >= len(accountMirrorRetries) {
			return saved
		}
		time.Sleep(accountMirrorRetries[try])
	}
}

// mirrorAccountToControlPlane sends one part of an account to the control plane,
// so that it can restore the account to a gateway that has lost it. again is
// whether another try can help.
func mirrorAccountToControlPlane(controlPlaneURL, adminToken, accountID string, part map[string]any) (saved, again bool) {
	bodyBytes, err := json.Marshal(part)
	if err != nil {
		return false, false
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(
		ctx,
		http.MethodPost,
		strings.TrimRight(controlPlaneURL, "/")+"/agentcc/account-pools/internal/mirror/",
		bytes.NewReader(bodyBytes),
	)
	if err != nil {
		return false, false
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Agentcc-Admin-Token", adminToken)
	client := &http.Client{Timeout: 3 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		slog.Warn("failed to mirror a connected account to the control plane", "account_id", accountID, "error", err)
		return false, true
	}
	defer resp.Body.Close()
	var answer struct {
		Mirrored *bool  `json:"mirrored"`
		Code     string `json:"code"`
	}
	_ = json.NewDecoder(io.LimitReader(resp.Body, 64<<10)).Decode(&answer)
	switch {
	case resp.StatusCode >= 200 && resp.StatusCode < 300:
		saved = answer.Mirrored == nil || *answer.Mirrored
		return saved, !saved
	case resp.StatusCode == http.StatusBadRequest && answer.Code == "missing_fields" && part["credentials"] == nil:
		oldControlPlaneOnce.Do(func() {
			slog.Warn("the control plane does not take the models of connected accounts yet; update it to keep them")
		})
		return false, false
	}
	slog.Warn("the control plane did not take a connected account", "account_id", accountID, "status", resp.StatusCode)
	return false, resp.StatusCode >= 500 || resp.StatusCode == http.StatusTooManyRequests
}
