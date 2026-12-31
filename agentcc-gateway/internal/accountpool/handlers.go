package accountpool

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"regexp"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const maxAccountPoolBodyBytes = 64 << 10 // 64 KiB

// storeUnavailableMessage is shown on the Connected accounts page as it is.
const storeUnavailableMessage = "This gateway has no writable place to keep connected accounts. " +
	"Set GATEWAY_POOL_STORE_PATH to a file it can write, or connect Redis, then restart it."

// providerStatusPattern finds the provider's HTTP status in the text of an
// ErrOAuthExchangeFailed. oauth.go writes it ahead of any word of the provider;
// a failure without an answer has none.
var providerStatusPattern = regexp.MustCompile(`status (\d{3})`)

// CallerResolver extracts and verifies the authenticated workspace/user caller from an HTTP request.
// It MUST fail closed (returning ErrUnauthenticated) whenever the request is unauthenticated.
type CallerResolver func(r *http.Request) (Caller, error)

// HeaderMirrorCredentials opts trusted server-to-server admin-token proxies
// into receiving fresh OAuth credential material so Django can encrypt and
// mirror it in Postgres for store-loss durability.
const HeaderMirrorCredentials = "X-Agentcc-Mirror-Credentials"

// HTTPHandler exposes the /v1/account-pools* REST API with strict authentication enforcement.
type HTTPHandler struct {
	mgr               *Manager
	resolveCaller     CallerResolver
	trustedAdminCheck func(*http.Request) bool
}

// SetTrustedAdminCheck installs a verifier that identifies trusted internal
// admin-token requests allowed to request OAuth mirror credentials.
func (h *HTTPHandler) SetTrustedAdminCheck(fn func(*http.Request) bool) {
	h.trustedAdminCheck = fn
}

func (h *HTTPHandler) wantsMirrorCredentials(r *http.Request) bool {
	if h == nil || h.trustedAdminCheck == nil || r == nil {
		return false
	}
	return h.trustedAdminCheck(r) && strings.TrimSpace(r.Header.Get(HeaderMirrorCredentials)) == "1"
}

// NewHTTPHandler creates an HTTPHandler backed by mgr and resolveCaller.
func NewHTTPHandler(mgr *Manager, resolveCaller CallerResolver) *HTTPHandler {
	return &HTTPHandler{
		mgr:           mgr,
		resolveCaller: resolveCaller,
	}
}

func (h *HTTPHandler) authenticate(w http.ResponseWriter, r *http.Request) (Caller, bool) {
	w.Header().Set("Cache-Control", "no-store")
	if h == nil || h.mgr == nil || h.resolveCaller == nil {
		writePoolError(w, http.StatusUnauthorized, "unauthorized", "Authentication required")
		return Caller{}, false
	}
	caller, err := h.resolveCaller(r)
	if err != nil || !caller.Valid() {
		writePoolError(w, http.StatusUnauthorized, "unauthorized", "A valid authenticated workspace credential is required")
		return Caller{}, false
	}
	return caller, true
}

// ListAccounts handles GET /v1/account-pools.
func (h *HTTPHandler) ListAccounts(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	accounts, err := h.mgr.ListAccounts(caller)
	if err != nil {
		writeMappedError(w, err)
		return
	}

	// Optional query filters: scope, provider, status
	scopeFilter := strings.TrimSpace(r.URL.Query().Get("scope"))
	providerFilter := strings.TrimSpace(r.URL.Query().Get("provider"))
	statusFilter := strings.TrimSpace(r.URL.Query().Get("status"))
	if scopeFilter != "" || providerFilter != "" || statusFilter != "" {
		filtered := make([]AccountView, 0, len(accounts))
		for _, a := range accounts {
			if scopeFilter != "" && string(a.Scope) != scopeFilter {
				continue
			}
			if providerFilter != "" && !strings.EqualFold(a.Provider, providerFilter) {
				continue
			}
			if statusFilter != "" && string(a.Status) != statusFilter {
				continue
			}
			filtered = append(filtered, a)
		}
		accounts = filtered
	}

	health, _ := h.mgr.HealthSummary(caller)
	policy := h.mgr.GetPolicy(caller.WorkspaceID)
	clientConfigs, _ := h.mgr.ListOAuthClientConfigs(caller)
	writePoolJSON(w, http.StatusOK, map[string]any{
		"object":               "list",
		"accounts":             accounts,
		"data":                 accounts,
		"health":               health,
		"policy":               policy,
		"providers":            OfficialProviderCatalog(),
		"oauth_providers":      h.mgr.OAuth().Providers(),
		"oauth_client_configs": clientConfigs,
	})
}

// CreateAccount handles POST /v1/account-pools.
func (h *HTTPHandler) CreateAccount(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	var req CreateAccountRequest
	if err := decodeJSONBody(r, &req); err != nil {
		writeDecodeError(w, err)
		return
	}
	view, err := h.mgr.CreateAccount(caller, req)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	writePoolJSON(w, http.StatusOK, h.mgr.discoverOnConnect(r.Context(), view))
}

// restoreAccountRequest is a saved account and the member who connected it.
type restoreAccountRequest struct {
	RehydrateAccountPayload
	OwnerUserID string `json:"owner_user_id"`
}

// RestoreAccount handles POST /-/account-pools/restore: the control plane puts back a
// shared account this gateway has lost. The account keeps its ID, pause and owner, unlike
// one that CreateAccount makes, so sending it again changes nothing.
func (h *HTTPHandler) RestoreAccount(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	var req restoreAccountRequest
	if err := decodeJSONBody(r, &req); err != nil {
		writeDecodeError(w, err)
		return
	}
	view, err := h.mgr.RestoreAccount(caller, req.OwnerUserID, req.RehydrateAccountPayload)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	writePoolJSON(w, http.StatusOK, view)
}

// UpdateAccount handles PATCH /v1/account-pools/{id}.
func (h *HTTPHandler) UpdateAccount(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	id := extractIDParam(r)
	if id == "" {
		writePoolError(w, http.StatusBadRequest, "invalid_request", "account id is required")
		return
	}
	var req UpdateAccountRequest
	if err := decodeJSONBody(r, &req); err != nil {
		writeDecodeError(w, err)
		return
	}
	view, err := h.mgr.UpdateAccount(caller, id, req)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	writePoolJSON(w, http.StatusOK, view)
}

// DeleteAccount handles DELETE /v1/account-pools/{id}.
func (h *HTTPHandler) DeleteAccount(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	id := extractIDParam(r)
	if id == "" {
		writePoolError(w, http.StatusBadRequest, "invalid_request", "account id is required")
		return
	}
	if err := h.mgr.DeleteAccount(caller, id); err != nil {
		writeMappedError(w, err)
		return
	}
	writePoolJSON(w, http.StatusOK, map[string]any{
		"deleted": true,
		"id":      id,
	})
}

// StartOAuth handles POST /v1/account-pools/oauth/start.
func (h *HTTPHandler) StartOAuth(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	var req OAuthStartRequest
	if err := decodeJSONBody(r, &req); err != nil {
		writeDecodeError(w, err)
		return
	}
	resp, err := h.mgr.StartOAuthAuthorizationWithContext(r.Context(), caller, req)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	writePoolJSON(w, http.StatusOK, resp)
}

// RefreshOAuth handles POST /v1/account-pools/{id}/oauth/refresh.
func (h *HTTPHandler) RefreshOAuth(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	id := extractAccountIDFromSubpath(r, "/oauth/refresh")
	if id == "" {
		writePoolError(w, http.StatusBadRequest, "invalid_request", "account id is required")
		return
	}
	view, mat, err := h.mgr.RefreshAccountOAuthWithMaterial(r.Context(), caller, id)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	if h.wantsMirrorCredentials(r) {
		matCopy := mat
		writePoolJSON(w, http.StatusOK, map[string]any{
			"account":     view,
			"credentials": &matCopy,
		})
		return
	}
	writePoolJSON(w, http.StatusOK, view)
}

// RefreshAccount handles POST /-/account-pools/{id}/refresh and /v1/account-pools/{id}/refresh.
func (h *HTTPHandler) RefreshAccount(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	id := extractAccountIDFromSubpath(r, "/refresh")
	if id == "" {
		writePoolError(w, http.StatusBadRequest, "invalid_request", "account id is required")
		return
	}
	res, err := h.mgr.RefreshAccount(r.Context(), caller, id)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	if !h.wantsMirrorCredentials(r) {
		res.MirrorCredentials = nil
	}
	writePoolJSON(w, http.StatusOK, res)
}

// ListOAuthClientConfigs handles GET /v1/account-pools/oauth/client-config.
func (h *HTTPHandler) ListOAuthClientConfigs(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	configs, err := h.mgr.ListOAuthClientConfigs(caller)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	writePoolJSON(w, http.StatusOK, map[string]any{
		"object":  "list",
		"configs": configs,
		"data":    configs,
	})
}

// SaveOAuthClientConfig handles POST /v1/account-pools/oauth/client-config.
func (h *HTTPHandler) SaveOAuthClientConfig(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	var req OAuthClientConfigRequest
	if err := decodeJSONBody(r, &req); err != nil {
		writeDecodeError(w, err)
		return
	}
	view, err := h.mgr.SaveOAuthClientConfig(caller, req)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	writePoolJSON(w, http.StatusOK, view)
}

// DeleteOAuthClientConfig handles DELETE /-/account-pools/oauth/client-config/{provider}.
func (h *HTTPHandler) DeleteOAuthClientConfig(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	const marker = "/oauth/client-config/"
	idx := strings.Index(r.URL.Path, marker)
	provider := ""
	if idx >= 0 {
		provider = strings.Trim(strings.TrimPrefix(r.URL.Path[idx+len(marker):], "/"), " ")
	}
	if provider == "" {
		writePoolError(w, http.StatusBadRequest, "invalid_request", "provider is required")
		return
	}
	if err := h.mgr.DeleteOAuthClientConfig(caller, provider); err != nil {
		writeMappedError(w, err)
		return
	}
	writePoolJSON(w, http.StatusOK, map[string]any{"deleted": true, "provider": provider})
}

// OAuthCallback handles GET /v1/account-pools/oauth/callback.
func (h *HTTPHandler) OAuthCallback(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	q := r.URL.Query()
	if oauthErr := strings.TrimSpace(q.Get("error")); oauthErr != "" {
		writePoolError(w, http.StatusBadRequest, "oauth_error", "Provider returned OAuth error: "+oauthErr)
		return
	}
	state := q.Get("state")
	code := q.Get("code")
	pending, mat, err := h.mgr.OAuth().ConsumeAndExchange(r.Context(), caller, state, code)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	view, err := h.mgr.CreateAccountFromOAuth(pending, mat)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	view = h.mgr.discoverOnConnect(r.Context(), view)
	res := OAuthCallbackResult{
		ModelsSync: view.ModelsSync,

		Account:  view,
		Provider: pending.Provider,
		State:    state,
	}
	if h.wantsMirrorCredentials(r) {
		matCopy := mat
		res.Credentials = &matCopy
	}
	writePoolJSON(w, http.StatusOK, res)
}

// ExchangeOAuth handles POST /v1/account-pools/oauth/exchange (and /-/account-pools/oauth/exchange)
// for Vorflux-style pasted callback_url or explicit {state, code} PKCE exchanges.
func (h *HTTPHandler) ExchangeOAuth(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	var req OAuthExchangeRequest
	if err := decodeJSONBody(r, &req); err != nil {
		writeDecodeError(w, err)
		return
	}
	pending, mat, err := h.mgr.OAuth().ExchangeCallback(r.Context(), caller, req)
	if err != nil {
		var pendingErr *DevicePollPendingError
		if errors.As(err, &pendingErr) {
			statusName := "authorization_pending"
			if errors.Is(err, ErrOAuthSlowDown) {
				statusName = "slow_down"
			}
			writePoolJSON(w, http.StatusAccepted, map[string]any{
				"status":   statusName,
				"pending":  true,
				"state":    pendingErr.State,
				"interval": pendingErr.Interval,
			})
			return
		}
		writeMappedError(w, err)
		return
	}
	view, err := h.mgr.CreateAccountFromOAuth(pending, mat)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	view = h.mgr.discoverOnConnect(r.Context(), view)
	res := OAuthCallbackResult{
		ModelsSync: view.ModelsSync,

		Account:  view,
		Provider: pending.Provider,
		State:    pending.State,
	}
	if h.wantsMirrorCredentials(r) {
		matCopy := mat
		res.Credentials = &matCopy
	}
	writePoolJSON(w, http.StatusOK, res)
}

// ListModels handles GET /v1/account-pools/models.
func (h *HTTPHandler) ListModels(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	models, err := h.mgr.ListPoolModels(caller)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	writePoolJSON(w, http.StatusOK, map[string]any{
		"object": "list",
		"models": models,
		"data":   models,
	})
}

// Health handles GET /v1/account-pools/health.
func (h *HTTPHandler) Health(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	summary, err := h.mgr.HealthSummary(caller)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	writePoolJSON(w, http.StatusOK, summary)
}

// GetPolicy handles GET /v1/account-pools/policy.
func (h *HTTPHandler) GetPolicy(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	writePoolJSON(w, http.StatusOK, h.mgr.GetPolicy(caller.WorkspaceID))
}

// UpdatePolicy handles POST or PUT /v1/account-pools/policy.
func (h *HTTPHandler) UpdatePolicy(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	var req UpdatePolicyRequest
	if err := decodeJSONBody(r, &req); err != nil {
		writeDecodeError(w, err)
		return
	}
	policy, err := h.mgr.UpdatePolicy(caller, req)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	writePoolJSON(w, http.StatusOK, policy)
}

// RefreshModels handles POST /v1/account-pools/models/refresh.
func (h *HTTPHandler) RefreshModels(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	res, err := h.mgr.RefreshModels(r.Context(), caller)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	writePoolJSON(w, http.StatusOK, res)
}

func extractAccountIDFromSubpath(r *http.Request, suffix string) string {
	if id := strings.TrimSpace(r.URL.Query().Get("id")); id != "" {
		return id
	}
	path := strings.TrimSuffix(r.URL.Path, "/")
	if strings.HasSuffix(path, suffix) {
		trimmed := strings.TrimSuffix(path, suffix)
		if idx := strings.LastIndex(trimmed, "/"); idx >= 0 {
			seg := strings.TrimSpace(trimmed[idx+1:])
			if seg != "" && seg != "account-pools" {
				return seg
			}
		}
	}
	return extractIDParam(r)
}

func extractIDParam(r *http.Request) string {
	if id := strings.TrimSpace(r.URL.Query().Get("id")); id != "" {
		return id
	}
	path := strings.TrimSuffix(r.URL.Path, "/")
	if idx := strings.LastIndex(path, "/"); idx >= 0 {
		seg := strings.TrimSpace(path[idx+1:])
		if seg != "" && seg != "account-pools" && seg != "models" && seg != "health" {
			return seg
		}
	}
	return ""
}

func decodeJSONBody(r *http.Request, dst any) error {
	if r.Body == nil {
		return errors.New("request body is required")
	}
	raw, err := io.ReadAll(io.LimitReader(r.Body, maxAccountPoolBodyBytes+1))
	if err != nil {
		return errors.New("failed to read request body")
	}
	if len(raw) > maxAccountPoolBodyBytes {
		return ErrBodyTooLarge
	}
	if len(raw) == 0 {
		return errors.New("request body is required")
	}
	if err := json.Unmarshal(raw, dst); err != nil {
		return errors.New("invalid JSON request body")
	}
	return nil
}

func writeDecodeError(w http.ResponseWriter, err error) {
	if errors.Is(err, ErrBodyTooLarge) {
		writePoolError(w, http.StatusRequestEntityTooLarge, "request_too_large", err.Error())
		return
	}
	writePoolError(w, http.StatusBadRequest, "invalid_request", err.Error())
}

func writeMappedError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, ErrUnauthenticated):
		writePoolError(w, http.StatusUnauthorized, "unauthorized", "Authentication required")
	case errors.Is(err, ErrForbidden):
		writePoolError(w, http.StatusForbidden, "forbidden", "Insufficient permissions for this account")
	case errors.Is(err, ErrNotFound):
		writePoolError(w, http.StatusNotFound, "not_found", "Account not found")
	case errors.Is(err, ErrBodyTooLarge):
		writePoolError(w, http.StatusRequestEntityTooLarge, "request_too_large", err.Error())
	case errors.Is(err, ErrQuotaExceeded):
		writePoolError(w, http.StatusTooManyRequests, "limit_exceeded", err.Error())
	case errors.Is(err, ErrOAuthOnly):
		writePoolError(w, http.StatusBadRequest, "oauth_only_required", err.Error())
	case errors.Is(err, ErrOAuthClientNotConfigured):
		writePoolError(w, http.StatusBadRequest, "oauth_client_not_configured", err.Error())
	case errors.Is(err, ErrDurableStoreRequired):
		writePoolError(w, http.StatusServiceUnavailable, "durable_store_required", err.Error())
	case errors.Is(err, ErrOAuthExpiredToken):
		writePoolError(w, http.StatusBadRequest, "oauth_expired_token", err.Error())
	case errors.Is(err, ErrOAuthAccessDenied):
		writePoolError(w, http.StatusBadRequest, "oauth_access_denied", err.Error())
	case errors.Is(err, ErrInvalidInput), errors.Is(err, ErrUnsupportedProvider), errors.Is(err, ErrInvalidOAuthState):
		writePoolError(w, http.StatusBadRequest, "invalid_request", err.Error())
	case errors.Is(err, ErrOAuthExchangeFailed):
		// Its text can hold words of the provider: only the status is for the log.
		status := "none"
		if found := providerStatusPattern.FindStringSubmatch(err.Error()); found != nil {
			status = found[1]
		}
		slog.Warn("oauth token exchange failed", "provider_status", status)
		writePoolError(w, http.StatusBadGateway, "oauth_exchange_failed", "OAuth token exchange failed")
	case errors.Is(err, ErrNoEligibleAccount):
		writePoolError(w, http.StatusServiceUnavailable, "no_eligible_account", "No eligible pooled account available")
	case errors.Is(err, ErrStoreUnavailable):
		// The cause names a path on the gateway's host: it is for the log only.
		slog.Error("account pool store write failed", "error", models.RedactSecrets(err.Error()))
		writePoolError(w, http.StatusServiceUnavailable, "pool_store_unavailable", storeUnavailableMessage)
	default:
		slog.Error("account pool request failed", "error", models.RedactSecrets(err.Error()))
		writePoolError(w, http.StatusInternalServerError, "internal_error", "Internal account pool error")
	}
}

func writePoolError(w http.ResponseWriter, status int, code, message string) {
	writePoolJSON(w, status, map[string]any{
		"error": map[string]any{
			"code":    code,
			"message": message,
			"type":    "account_pool_error",
		},
	})
}

func writePoolJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

func (h *HTTPHandler) GetUsage(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	id := extractAccountIDFromSubpath(r, "/usage")
	if id == "" {
		writePoolError(w, http.StatusBadRequest, "invalid_request", "account id is required")
		return
	}
	view, err := h.mgr.GetAccount(caller, id)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	writePoolJSON(w, http.StatusOK, map[string]any{"account_id": id, "quota": view.Quota})
}
func (h *HTTPHandler) RefreshUsage(w http.ResponseWriter, r *http.Request) {
	caller, ok := h.authenticate(w, r)
	if !ok {
		return
	}
	id := extractAccountIDFromSubpath(r, "/usage/refresh")
	if id == "" {
		writePoolError(w, http.StatusBadRequest, "invalid_request", "account id is required")
		return
	}
	_, err := h.mgr.GetAccount(caller, id)
	if err != nil {
		writeMappedError(w, err)
		return
	}
	acct, exists := h.mgr.store.Get(id)
	if !exists || acct.WorkspaceID != caller.WorkspaceID {
		writePoolError(w, http.StatusNotFound, "not_found", "Account not found")
		return
	}
	if !CanAccess(caller, acct) {
		writePoolError(w, http.StatusForbidden, "forbidden", "Insufficient permissions for this account")
		return
	}
	quota, cached, source, probeErr := h.mgr.refreshUsage(r.Context(), acct)
	if quota.LimitReset != nil && !CanMutate(caller, acct) {
		status := *quota.LimitReset // the reading is kept for other callers
		status.CanReset = false
		quota.LimitReset = &status
	}
	if probeErr != nil {
		// Probe failures are honest and visible, while retaining any prior quota.
		if quota.UsageSource == "" {
			quota.UsageSource = source
		}
		writePoolJSON(w, http.StatusOK, map[string]any{
			"account_id": id, "quota": quota, "refreshed": false, "cached": cached,
			"usage_source": source, "probe_error": sanitizeUsageProbeError(source, probeErr), "next_refresh_after_seconds": 30,
		})
		return
	}
	writePoolJSON(w, http.StatusOK, map[string]any{
		"account_id": id, "quota": quota, "refreshed": true, "cached": cached,
		"usage_source": source, "next_refresh_after_seconds": 30,
	})
}

func sanitizeUsageProbeError(source string, err error) string {
	switch source {
	case "unsupported_provider":
		return "provider has no live usage endpoint"
	case "upstream_probe_error":
		// Any other failure can name a host or an address.
		var refused *upstreamRefusal
		if errors.As(err, &refused) {
			return "upstream usage probe failed: " + refused.Error()
		}
		return "upstream usage probe failed"
	case "probe_error":
		return "unable to refresh account usage"
	default:
		if err != nil {
			return "usage refresh failed"
		}
		return ""
	}
}

// refreshUsage performs a provider-specific live usage probe, with a per-account
// 30 second cache floor to prevent refresh storms. Failed probes are cached too.
func (m *Manager) refreshUsage(ctx context.Context, acct *Account) (QuotaSnapshot, bool, string, error) {
	return m.readUsage(ctx, acct, false)
}

// readUsage is refreshUsage, which with force asks the provider in any case.
func (m *Manager) readUsage(ctx context.Context, acct *Account, force bool) (QuotaSnapshot, bool, string, error) {
	if acct == nil {
		return QuotaSnapshot{}, false, "probe_error", fmt.Errorf("account not found")
	}
	now := m.now().UTC()
	m.usageMu.Lock()
	if m.usageRefresh != nil {
		if prev, ok := m.usageRefresh[acct.ID]; ok && !force && now.Sub(prev.at) < 30*time.Second {
			m.usageMu.Unlock()
			return prev.quota, true, prev.source, prev.err
		}
	}
	if m.usageInflight == nil {
		m.usageInflight = make(map[string]chan struct{})
	}
	if wait, ok := m.usageInflight[acct.ID]; ok {
		m.usageMu.Unlock()
		select {
		case <-wait:
		case <-ctx.Done():
			return m.quota.Snapshot(acct), false, "probe_error", ctx.Err()
		}
		return m.readUsage(ctx, acct, force)
	}
	wait := make(chan struct{})
	m.usageInflight[acct.ID] = wait
	m.usageMu.Unlock()
	defer func() {
		m.usageMu.Lock()
		if cur, ok := m.usageInflight[acct.ID]; ok && cur == wait {
			delete(m.usageInflight, acct.ID)
			close(wait)
		}
		m.usageMu.Unlock()
	}()

	isCodex := IsCodexOAuthAccount(acct, CredentialMaterial{})
	isAnthropic := hasAnthropicUsage(acct)
	base := ""
	switch {
	case isCodex:
		base = codexBackendBase + codexUsagePath
		if m.providerBaseOverrides != nil {
			if ov := strings.TrimRight(strings.TrimSpace(m.providerBaseOverrides["codex-usage"]), "/"); ov != "" {
				base = ov + codexUsagePath
			}
		}
	case isAnthropic:
		base = "https://api.anthropic.com/api/oauth/usage"
		if m.providerBaseOverrides != nil {
			if ov := strings.TrimRight(strings.TrimSpace(m.providerBaseOverrides["anthropic-usage"]), "/"); ov != "" {
				base = ov + "/api/oauth/usage"
			}
		}
	default:
		return m.cacheUsageProbe(acct.ID, m.quota.Snapshot(acct), false, "unsupported_provider", fmt.Errorf("provider has no live usage endpoint"))
	}
	if m.refreshClient == nil {
		return m.cacheUsageProbe(acct.ID, m.quota.Snapshot(acct), false, "probe_error", fmt.Errorf("usage refresh HTTP client unavailable"))
	}
	mat, err := m.vault.Decrypt(acct.WorkspaceID, acct.ID, acct.Ciphertext)
	if err == nil && mat.ActiveSecret() == "" {
		err = fmt.Errorf("account credentials are empty")
	}
	if err != nil {
		return m.cacheUsageProbe(acct.ID, m.quota.Snapshot(acct), false, "probe_error", err)
	}
	probeCtx, cancel := context.WithTimeout(ctx, usageProbeTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(probeCtx, http.MethodGet, base, nil)
	if err != nil {
		return m.cacheUsageProbe(acct.ID, m.quota.Snapshot(acct), false, "probe_error", err)
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("Authorization", "Bearer "+mat.ActiveSecret())
	if isAnthropic {
		req.Header.Set("anthropic-beta", AnthropicOAuthBetaHeader)
	}
	if isCodex {
		for k, v := range codexAccountHeaders(acct, mat) {
			req.Header.Set(k, v)
		}
	}
	resp, err := m.refreshClient.Do(req)
	if err != nil {
		return m.cacheUsageProbe(acct.ID, m.quota.Snapshot(acct), false, "upstream_probe_error", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return m.cacheUsageProbe(acct.ID, m.quota.Snapshot(acct), false, "upstream_probe_error", refusalOf(acct, "usage", resp))
	}
	body, readErr := io.ReadAll(io.LimitReader(resp.Body, 512<<10))
	if readErr != nil {
		return m.cacheUsageProbe(acct.ID, m.quota.Snapshot(acct), false, "upstream_probe_error", readErr)
	}
	upd, parseErr := parseUsageProbePayload(body, isAnthropic, isCodex, now)
	if parseErr != nil {
		return m.cacheUsageProbe(acct.ID, m.quota.Snapshot(acct), false, "upstream_probe_error", parseErr)
	}
	upd.Source = "upstream_probe"
	upd.SyncedAt = now
	if upd.LimitReset != nil && upd.LimitReset.Count > 0 {
		// Without the details the count still stands; when they expire is unknown.
		if reading, err := m.readResetCredits(probeCtx, acct, mat); err == nil {
			upd.LimitReset.Credits = reading.Credits
		}
	}
	m.quota.ApplyUsageProbe(acct.ID, upd)
	m.shareUsage(acct.ID, upd)
	quota := m.quota.Snapshot(acct)
	return m.cacheUsageProbe(acct.ID, quota, false, "upstream_probe", nil)
}

func parseUsageProbePayload(body []byte, isAnthropic, isCodex bool, now time.Time) (UsageProbeUpdate, error) {
	var raw map[string]any
	if err := json.Unmarshal(body, &raw); err != nil {
		return UsageProbeUpdate{}, fmt.Errorf("invalid upstream usage JSON")
	}
	var upd UsageProbeUpdate
	if v, ok := raw["plan_type"].(string); ok {
		upd.PlanType = strings.TrimSpace(v)
	}
	if v, ok := raw["overage_status"].(string); ok {
		upd.OverageStatus = strings.TrimSpace(v)
	}

	if isAnthropic {
		var anth struct {
			FiveHour *struct {
				Utilization *float64 `json:"utilization"`
				ResetsAt    string   `json:"resets_at"`
				Status      string   `json:"status"`
			} `json:"five_hour"`
			SevenDay *struct {
				Utilization *float64 `json:"utilization"`
				ResetsAt    string   `json:"resets_at"`
				Status      string   `json:"status"`
			} `json:"seven_day"`
			ExtraUsage *struct {
				IsEnabled *bool  `json:"is_enabled"`
				Status    string `json:"status"`
			} `json:"extra_usage"`
		}
		if json.Unmarshal(body, &anth) == nil {
			addAnthWindow := func(name string, winSec int64, util *float64, resetsAt, status string) {
				if util == nil && strings.TrimSpace(resetsAt) == "" && strings.TrimSpace(status) == "" {
					return
				}
				w := QuotaWindow{Name: name, WindowSeconds: winSec, Status: strings.TrimSpace(status), UsageUnknown: util == nil}
				if util != nil {
					used := clampPct(*util)
					w.UsedPct = used
					w.RemainingPct = round2(100 - used)
				}
				if t, ok := parseResetHeader(resetsAt, now); ok {
					w.ResetsAt = &t
					if t.After(now) {
						w.ResetAfterSec = int64(t.Sub(now).Seconds())
					}
				}
				upd.Windows = append(upd.Windows, w)
			}
			if anth.FiveHour != nil {
				addAnthWindow("5h", 18000, anth.FiveHour.Utilization, anth.FiveHour.ResetsAt, anth.FiveHour.Status)
			}
			if anth.SevenDay != nil {
				addAnthWindow("7d", 604800, anth.SevenDay.Utilization, anth.SevenDay.ResetsAt, anth.SevenDay.Status)
			}
			if anth.ExtraUsage != nil && upd.OverageStatus == "" {
				if s := strings.TrimSpace(anth.ExtraUsage.Status); s != "" {
					upd.OverageStatus = s
				} else if anth.ExtraUsage.IsEnabled != nil {
					if *anth.ExtraUsage.IsEnabled {
						upd.OverageStatus = "enabled"
					} else {
						upd.OverageStatus = "disabled"
					}
				}
			}
		}
	}

	if isCodex {
		type codexWindow struct {
			UsedPercent        *float64        `json:"used_percent"`
			LimitWindowSeconds int64           `json:"limit_window_seconds"`
			ResetAfterSeconds  int64           `json:"reset_after_seconds"`
			ResetAt            json.RawMessage `json:"reset_at"`
		}
		var codex struct {
			PlanType  string `json:"plan_type"`
			RateLimit *struct {
				Allowed         *bool        `json:"allowed"`
				LimitReached    *bool        `json:"limit_reached"`
				PrimaryWindow   *codexWindow `json:"primary_window"`
				SecondaryWindow *codexWindow `json:"secondary_window"`
			} `json:"rate_limit"`
			ResetCredits *struct {
				AvailableCount *int `json:"available_count"`
			} `json:"rate_limit_reset_credits"`
		}
		if json.Unmarshal(body, &codex) == nil {
			if strings.TrimSpace(codex.PlanType) != "" {
				upd.PlanType = strings.TrimSpace(codex.PlanType)
			}
			if codex.ResetCredits != nil && codex.ResetCredits.AvailableCount != nil {
				upd.LimitReset = &limitResetReading{Count: *codex.ResetCredits.AvailableCount}
			}
			if codex.RateLimit != nil {
				limitReached := codex.RateLimit.LimitReached != nil && *codex.RateLimit.LimitReached
				rlStatus := ""
				if !limitReached && codex.RateLimit.Allowed != nil && *codex.RateLimit.Allowed {
					rlStatus = "allowed"
				}
				addCodexWindow := func(name string, cw *codexWindow) {
					if cw == nil {
						return
					}
					w := QuotaWindow{
						Name:          name,
						WindowSeconds: cw.LimitWindowSeconds,
						ResetAfterSec: cw.ResetAfterSeconds,
						Status:        rlStatus,
						UsageUnknown:  cw.UsedPercent == nil,
					}
					if cw.UsedPercent != nil {
						used := clampPct(*cw.UsedPercent)
						w.UsedPct = used
						w.RemainingPct = round2(100 - used)
					}
					if len(cw.ResetAt) > 0 && string(cw.ResetAt) != "null" {
						var s string
						if json.Unmarshal(cw.ResetAt, &s) != nil {
							s = strings.TrimSpace(string(cw.ResetAt))
						}
						if t, ok := parseResetHeader(s, now); ok {
							w.ResetsAt = &t
							if w.ResetAfterSec == 0 && t.After(now) {
								w.ResetAfterSec = int64(t.Sub(now).Seconds())
							}
						}
					}
					if w.ResetsAt == nil && cw.ResetAfterSeconds > 0 {
						t := now.Add(time.Duration(cw.ResetAfterSeconds) * time.Second)
						w.ResetsAt = &t
					}
					upd.Windows = append(upd.Windows, w)
				}
				addCodexWindow("primary", codex.RateLimit.PrimaryWindow)
				addCodexWindow("secondary", codex.RateLimit.SecondaryWindow)
				if limitReached {
					markLimitReached(upd.Windows)
				}
			}
		}
	}
	return upd, nil
}

// markLimitReached marks which windows a used-up limit is about: the provider
// says only that one of them is. That is each full one, or else the fullest.
func markLimitReached(windows []QuotaWindow) {
	fullest := -1
	for i, w := range windows {
		if w.UsedPct >= 100 {
			windows[i].Status = "rejected"
		} else if !w.UsageUnknown {
			windows[i].Status = "allowed"
		}
		if (!w.UsageUnknown || len(windows) == 1) && (fullest < 0 || w.UsedPct > windows[fullest].UsedPct) {
			fullest = i
		}
	}
	if fullest >= 0 {
		windows[fullest].Status = "rejected"
	}
}

// usageProbeTimeout bounds one read of an account's usage.
const usageProbeTimeout = 10 * time.Second

// EnableUsageProbes makes the manager read an account's live usage and models by itself
// once it is connected, and its usage when its tokens are refreshed. Without it only the
// refresh calls do.
func (m *Manager) EnableUsageProbes() { m.usageProbes.Store(true) }

// probeUsageInBackground reads the live usage of the account with id, best effort and
// without holding up the call that gave it new credentials. A failure cached for the old
// ones is dropped first.
func (m *Manager) probeUsageInBackground(id string) {
	if !m.usageProbes.Load() {
		return
	}
	m.usageMu.Lock()
	if prev, ok := m.usageRefresh[id]; ok && prev.err != nil {
		delete(m.usageRefresh, id)
	}
	m.usageMu.Unlock()
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), usageProbeTimeout)
		defer cancel()
		acct, ok := m.store.Get(id)
		if !ok {
			return
		}
		if _, _, source, err := m.refreshUsage(ctx, acct); err != nil {
			slog.Debug("account usage probe failed", "account_id", id, "reason", sanitizeUsageProbeError(source, err))
		}
	}()
}

func (m *Manager) cacheUsageProbe(id string, quota QuotaSnapshot, cached bool, source string, probeErr error) (QuotaSnapshot, bool, string, error) {
	m.usageMu.Lock()
	defer m.usageMu.Unlock()
	if m.usageRefresh == nil {
		m.usageRefresh = make(map[string]usageRefreshResult)
	}
	m.usageRefresh[id] = usageRefreshResult{at: m.now().UTC(), quota: quota, source: source, err: probeErr}
	return quota, cached, source, probeErr
}
