package server

import (
	"encoding/json"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// registerKeyRoutes registers caller self-inspection routes for the active API key.
func (s *Server) registerKeyRoutes(router *Router) {
	router.Handle("GET", "/v1/key", s.getCallerKeyHandler)
}

// authenticateCallerKey resolves the authenticated API key from KeyAuth middleware
// against the live KeyStore. It always fails closed (401) if no active key is bound,
// even when auth middleware is disabled on the server.
func (s *Server) authenticateCallerKey(w http.ResponseWriter, r *http.Request) (auth.Identity, *auth.APIKey, bool) {
	id, ok := middleware.KeyIdentity(r.Context())
	if !ok || id.KeyID == "" || s.keyStore == nil {
		models.WriteError(w, models.ErrUnauthorized("A valid API key is required"))
		return auth.Identity{}, nil, false
	}
	key := s.keyStore.Snapshot(s.keyStore.Get(id.KeyID))
	if key == nil || !key.IsActive() {
		models.WriteError(w, models.ErrUnauthorized("API key is inactive, expired, or revoked"))
		return auth.Identity{}, nil, false
	}
	return id, key, true
}

type callerKeyRateLimit struct {
	RPM int `json:"rpm"`
	TPM int `json:"tpm"`
}

type callerKeyCredits struct {
	BalanceUSD    float64 `json:"balance_usd"`
	BalanceMicros int64   `json:"balance_micros"`
}

type callerKeyBudget struct {
	LimitUSD float64 `json:"limit_usd"`
	Period   string  `json:"period,omitempty"`
	Currency string  `json:"currency"`
	Hard     bool    `json:"hard"`
	Action   string  `json:"action,omitempty"`
	// What the budget counted in its current period, and what is left of it.
	// Both are left out while the gateway does not know the spend.
	SpentUSD     *float64 `json:"spent_usd,omitempty"`
	RemainingUSD *float64 `json:"remaining_usd,omitempty"`
}

type callerKeyAdmissionCap struct {
	LimitUSD float64 `json:"limit_usd"`
	Period   string  `json:"period"`
	Currency string  `json:"currency"`
	Hard     bool    `json:"hard"`
	Action   string  `json:"action,omitempty"`
}

type callerKeyInfo struct {
	ID               string                 `json:"id"`
	KeyPrefix        string                 `json:"key_prefix"`
	Name             string                 `json:"name"`
	Owner            string                 `json:"owner,omitempty"`
	Status           string                 `json:"status"`
	KeyType          string                 `json:"key_type,omitempty"`
	IsManaged        bool                   `json:"is_managed"`
	OrgID            string                 `json:"org_id,omitempty"`
	CreatedAt        time.Time              `json:"created_at"`
	UpdatedAt        time.Time              `json:"updated_at"`
	ExpiresAt        *time.Time             `json:"expires_at,omitempty"`
	IsExpired        bool                   `json:"is_expired"`
	AllowedModels    []string               `json:"allowed_models,omitempty"`
	AllowedProviders []string               `json:"allowed_providers,omitempty"`
	AllowedTools     []string               `json:"allowed_tools,omitempty"`
	DeniedTools      []string               `json:"denied_tools,omitempty"`
	MCPAllowedTools  []string               `json:"mcp_allowed_tools,omitempty"`
	MCPDeniedTools   []string               `json:"mcp_denied_tools,omitempty"`
	RateLimits       callerKeyRateLimit     `json:"rate_limits"`
	Credits          *callerKeyCredits      `json:"credits,omitempty"`
	Budget           *callerKeyBudget       `json:"budget,omitempty"`
	AdmissionCap     *callerKeyAdmissionCap `json:"admission_cap,omitempty"`
}

// getCallerKeyHandler handles GET /v1/key, returning non-secret metadata,
// limits, expiry, model/tool scopes, managed credit balance, configured
// budget caps, and the spend of the key's budget for the caller's own API key.
func (s *Server) getCallerKeyHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	id, key, ok := s.authenticateCallerKey(w, r)
	if !ok {
		return
	}

	mcpAllowed, mcpDenied := key.MCPToolLists()
	info := callerKeyInfo{
		ID:               key.ID,
		KeyPrefix:        key.KeyPrefix,
		Name:             key.Name,
		Owner:            key.Owner,
		Status:           key.Status,
		KeyType:          key.KeyType,
		IsManaged:        key.IsManaged(),
		OrgID:            id.OrgID,
		CreatedAt:        key.CreatedAt,
		UpdatedAt:        key.UpdatedAt,
		ExpiresAt:        key.ExpiresAt,
		IsExpired:        key.IsExpired(),
		AllowedModels:    key.AllowedModels,
		AllowedProviders: key.AllowedProviders,
		AllowedTools:     key.AllowedTools,
		DeniedTools:      key.DeniedTools,
		MCPAllowedTools:  mcpAllowed,
		MCPDeniedTools:   mcpDenied,
		RateLimits: callerKeyRateLimit{
			RPM: key.RateLimitRPM,
			TPM: key.RateLimitTPM,
		},
	}

	if key.IsManaged() {
		info.Credits = &callerKeyCredits{
			BalanceUSD:    key.BalanceUSD(),
			BalanceMicros: key.BalanceMicros(),
		}
	}

	if s.TenantStore != nil && id.OrgID != "" {
		if orgCfg := s.TenantStore.Get(id.OrgID); orgCfg != nil && orgCfg.RateLimiting != nil && orgCfg.RateLimiting.Enabled {
			// The limit that holds: the organization's per key, where the key has none of
			// its own or a looser one.
			every := orgCfg.RateLimiting.ResolveBucket(tenant.RateLimitScopeKey, key.ID, key.Name, key.KeyPrefix)
			held := func(own, every int) int {
				if own == 0 || every > 0 && every < own && key.LimitsOnlyTighten() {
					return every
				}
				return own
			}
			info.RateLimits.RPM = held(info.RateLimits.RPM, int(every.RPM))
			info.RateLimits.TPM = held(info.RateLimits.TPM, int(every.TPM))
		}
		if orgCfg := s.TenantStore.Get(id.OrgID); orgCfg != nil && orgCfg.Budgets != nil {
			if budgetKey, keyBudget := lookupOrgKeyBudget(orgCfg.Budgets, key); keyBudget != nil {
				period := keyBudget.Period
				if period == "" {
					period = orgCfg.Budgets.DefaultPeriod
				}
				if period == "" {
					period = "monthly"
				}
				hard := true
				if keyBudget.Hard != nil {
					hard = *keyBudget.Hard
				}
				info.Budget = &callerKeyBudget{
					LimitUSD: keyBudget.Limit,
					Period:   period,
					Currency: "USD",
					Hard:     hard,
					Action:   keyBudget.LevelAction(),
				}
				info.Budget.SpentUSD, info.Budget.RemainingUSD = s.keyBudgetSpend(id.OrgID, key, budgetKey, period, keyBudget.Limit)
			}
			if capCfg := orgCfg.Budgets.KeyIDs[key.ID]; capCfg != nil && capCfg.Limit != nil {
				hard := true
				if capCfg.Hard != nil {
					hard = *capCfg.Hard
				}
				info.AdmissionCap = &callerKeyAdmissionCap{
					LimitUSD: *capCfg.Limit,
					Period:   capCfg.CapPeriod(),
					Currency: "USD",
					Hard:     hard,
					Action:   capCfg.Action,
				}
			}
		}
	}

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(map[string]any{
		"object": "api_key",
		"data":   info,
	})
}

// lookupOrgKeyBudget resolves the active org-config key budget matching key
// using the same candidate identifiers enforced by the budget plugin
// (key ID, key name, and key prefix), with the identifier it is stored under.
func lookupOrgKeyBudget(budgets *tenant.BudgetsConfig, key *auth.APIKey) (string, *tenant.BudgetLevelConfig) {
	if budgets == nil || !budgets.Enabled || len(budgets.Keys) == 0 || key == nil {
		return "", nil
	}
	for _, cand := range []string{key.ID, key.Name, key.KeyPrefix} {
		if cand == "" {
			continue
		}
		if cfg := budgets.Keys[cand]; cfg != nil && cfg.Limit > 0 {
			return cand, cfg
		}
	}
	return "", nil
}
