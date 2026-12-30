package accountpool

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

const maxAccountPoolBodyBytes = 64 << 10 // 64 KiB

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
	res := OAuthCallbackResult{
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
	res := OAuthCallbackResult{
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
		writePoolError(w, http.StatusBadGateway, "oauth_exchange_failed", "OAuth token exchange failed")
	case errors.Is(err, ErrNoEligibleAccount):
		writePoolError(w, http.StatusServiceUnavailable, "no_eligible_account", "No eligible pooled account available")
	default:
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
	if probeErr != nil {
		// Probe failures are honest and visible, while retaining any prior quota.
		if quota.UsageSource == "" {
			quota.UsageSource = source
		}
		writePoolJSON(w, http.StatusOK, map[string]any{
			"account_id": id, "quota": quota, "refreshed": false, "cached": cached,
			"usage_source": source, "probe_error": probeErr.Error(), "next_refresh_after_seconds": 30,
		})
		return
	}
	writePoolJSON(w, http.StatusOK, map[string]any{
		"account_id": id, "quota": quota, "refreshed": true, "cached": cached,
		"usage_source": source, "next_refresh_after_seconds": 30,
	})
}

// refreshUsage performs a provider-specific live usage probe, with a per-account
// 30 second cache floor to prevent refresh storms. Failed probes are cached too.
func (m *Manager) refreshUsage(ctx context.Context, acct *Account) (QuotaSnapshot, bool, string, error) {
	if acct == nil {
		return QuotaSnapshot{}, false, "probe_error", fmt.Errorf("account not found")
	}
	now := m.now().UTC()
	m.usageMu.Lock()
	if m.usageRefresh != nil {
		if prev, ok := m.usageRefresh[acct.ID]; ok && now.Sub(prev.at) < 30*time.Second {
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
			return QuotaSnapshot{}, false, "probe_error", ctx.Err()
		}
		return m.refreshUsage(ctx, acct)
	}
	wait := make(chan struct{})
	m.usageInflight[acct.ID] = wait
	m.usageMu.Unlock()
	base := ""
	if IsCodexOAuthAccount(acct, CredentialMaterial{}) {
		base = "https://chatgpt.com/backend-api/wham/usage"
	} else if strings.EqualFold(strings.TrimSpace(acct.Provider), "anthropic") || strings.EqualFold(strings.TrimSpace(acct.OAuthProvider), "anthropic") {
		base = "https://api.anthropic.com/api/oauth/usage"
	} else {
		return m.cacheUsageProbe(acct.ID, QuotaSnapshot{}, false, "unsupported_provider", fmt.Errorf("provider has no live usage endpoint"))
	}
	mat, err := m.vault.Decrypt(acct.WorkspaceID, acct.ID, acct.Ciphertext)
	if err == nil && mat.ActiveSecret() == "" {
		err = fmt.Errorf("account credentials are empty")
	}
	if err != nil {
		return m.cacheUsageProbe(acct.ID, QuotaSnapshot{}, false, "probe_error", err)
	}
	probeCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(probeCtx, http.MethodGet, base, nil)
	if err != nil {
		return m.cacheUsageProbe(acct.ID, QuotaSnapshot{}, false, "probe_error", err)
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("Authorization", "Bearer "+mat.ActiveSecret())
	if strings.Contains(base, "anthropic.com") {
		req.Header.Set("anthropic-beta", "oauth-2025-04-20")
	}
	if id := strings.TrimSpace(acct.ChatGPTAccountID); id != "" {
		req.Header.Set("ChatGPT-Account-Id", id)
	} else if id := strings.TrimSpace(mat.ChatGPTAccountID); id != "" {
		req.Header.Set("ChatGPT-Account-Id", id)
	}
	resp, err := m.refreshClient.Do(req)
	if err != nil {
		return m.cacheUsageProbe(acct.ID, QuotaSnapshot{}, false, "upstream_probe_error", err)
	}
	defer resp.Body.Close()
	body, readErr := io.ReadAll(io.LimitReader(resp.Body, 512<<10))
	if readErr != nil {
		return m.cacheUsageProbe(acct.ID, QuotaSnapshot{}, false, "upstream_probe_error", readErr)
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return m.cacheUsageProbe(acct.ID, QuotaSnapshot{}, false, "upstream_probe_error", fmt.Errorf("upstream usage returned HTTP %d", resp.StatusCode))
	}
	var payload map[string]any
	if err := json.Unmarshal(body, &payload); err != nil {
		return m.cacheUsageProbe(acct.ID, QuotaSnapshot{}, false, "upstream_probe_error", fmt.Errorf("invalid upstream usage JSON"))
	}
	quota := m.quota.Snapshot(acct)
	quota.UsageSource = "upstream_probe"
	quota.UsageSyncedAt = &now
	if v, ok := payload["plan_type"].(string); ok {
		quota.PlanType = v
	}
	if v, ok := payload["overage_status"].(string); ok {
		quota.OverageStatus = v
	}
	return m.cacheUsageProbe(acct.ID, quota, false, "upstream_probe", nil)
}

func (m *Manager) cacheUsageProbe(id string, quota QuotaSnapshot, cached bool, source string, probeErr error) (QuotaSnapshot, bool, string, error) {
	m.usageMu.Lock()
	defer m.usageMu.Unlock()
	if m.usageRefresh == nil {
		m.usageRefresh = make(map[string]usageRefreshResult)
	}
	m.usageRefresh[id] = usageRefreshResult{at: m.now().UTC(), quota: quota, source: source, err: probeErr}
	if wait, ok := m.usageInflight[id]; ok {
		delete(m.usageInflight, id)
		close(wait)
	}
	return quota, cached, source, probeErr
}
