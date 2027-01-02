package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/mcp/vserver"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// registerKeyRoutes registers caller self-inspection routes for the active API key.
func (s *Server) registerKeyRoutes(router *Router) {
	router.Handle("GET", "/v1/key", s.getCallerKeyHandler)
	router.Handle("GET", "/v1/limits", s.getCallerLimitsHandler)
	// This is an admin read route. Registering it here keeps the route contract
	// with the limits implementation; the router redirects /-/ paths to the
	// dedicated admin listener when one is configured.
	router.Handle("GET", "/-/orgs/{org_id}/limits/usage", s.adminCanonicalLimitsUsage)
	s.registerDeviceAuthRoutes(router)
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
	RPM          int        `json:"rpm"`
	TPM          int        `json:"tpm"`
	UsedRPM      int64      `json:"used_rpm,omitempty"`
	UsedTPM      int64      `json:"used_tpm,omitempty"`
	RemainingRPM int64      `json:"remaining_rpm,omitempty"`
	RemainingTPM int64      `json:"remaining_tpm,omitempty"`
	ResetAt      *time.Time `json:"reset_at,omitempty"`
	ResetsAt     *time.Time `json:"resets_at,omitempty"`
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

type callerKeyBundle struct {
	Tier           string `json:"tier,omitempty"`
	IsPromo        bool   `json:"is_promo,omitempty"`
	PromoExpiresAt string `json:"promo_expires_at,omitempty"`
	BillingMode    string `json:"billing_mode,omitempty"`
	Subject        string `json:"subject,omitempty"`
	AuthMethod     string `json:"auth_method,omitempty"`
	Surface        string `json:"surface,omitempty"`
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
	Bundle           *callerKeyBundle       `json:"bundle,omitempty"`
	MCP              *callerKeyMCP          `json:"mcp,omitempty"`
}

type callerKeyMCPVirtualServer struct {
	ID          string `json:"id,omitempty"`
	Slug        string `json:"slug"`
	Title       string `json:"title,omitempty"`
	Description string `json:"description,omitempty"`
	Endpoint    string `json:"endpoint"`
	Mode        string `json:"mode,omitempty"`
	Default     bool   `json:"default,omitempty"`
}

type callerKeyMCPConnectedApp struct {
	ServerID       string `json:"server_id"`
	AppID          string `json:"app_id,omitempty"`
	CredentialMode string `json:"credential_mode,omitempty"`
	Enabled        bool   `json:"enabled"`
}

type callerKeyMCP struct {
	Enabled              bool                        `json:"enabled"`
	Endpoint             string                      `json:"endpoint,omitempty"`
	DefaultVirtualServer string                      `json:"default_virtual_server,omitempty"`
	VirtualServers       []callerKeyMCPVirtualServer `json:"virtual_servers"`
	ConnectedApps        []callerKeyMCPConnectedApp  `json:"connected_apps"`
}

func (s *Server) publicMCPEndpoint() string {
	ep := "/mcp"
	if s != nil && s.cfg != nil {
		ep = mcpEndpoint(s.cfg)
		if pub := strings.TrimRight(strings.TrimSpace(s.cfg.MCP.PublicURL), "/"); pub != "" {
			return pub + ep
		}
	}
	return ep
}

func parseCommaGroups(raw string) []string {
	if strings.TrimSpace(raw) == "" {
		return nil
	}
	var out []string
	for _, part := range strings.Split(raw, ",") {
		if g := strings.TrimSpace(part); g != "" {
			out = append(out, g)
		}
	}
	return out
}

func catalogAppIDFromRef(catalogRef, fallback string) string {
	ref := strings.TrimSpace(catalogRef)
	if ref != "" {
		if app, _, ok := strings.Cut(ref, "/"); ok && strings.TrimSpace(app) != "" {
			return strings.TrimSpace(app)
		}
	}
	return strings.TrimSpace(fallback)
}

func (s *Server) callerMCPDiscovery(orgID, keyID, userID string, groups []string, keyMeta map[string]string) *callerKeyMCP {
	info := &callerKeyMCP{
		Enabled:        false,
		VirtualServers: []callerKeyMCPVirtualServer{},
		ConnectedApps:  []callerKeyMCPConnectedApp{},
	}
	if s == nil || s.cfg == nil || !s.cfg.MCP.Enabled || s.mcp == nil {
		return info
	}
	mcpPath := mcpEndpoint(s.cfg)
	if len(keyMeta) > 0 {
		if sc := keyscope.Parse(keyMeta); !sc.Allows(http.MethodPost, mcpPath, mcpPath) {
			return info
		}
	}
	endpoint := s.publicMCPEndpoint()
	var orgCfg *tenant.OrgConfig
	if s.TenantStore != nil && strings.TrimSpace(orgID) != "" {
		orgCfg = s.TenantStore.Get(strings.TrimSpace(orgID))
	}
	if orgCfg != nil && orgCfg.MCP != nil {
		if !orgCfg.MCP.Enabled {
			return info
		}
		info.Enabled = true
		info.Endpoint = endpoint

		principal := vserver.Principal{
			KeyID:  strings.TrimSpace(keyID),
			UserID: strings.TrimSpace(userID),
			Groups: groups,
		}

		defaultSlug := ""
		defaultID := ""
		if defVS, ok := orgCfg.MCPDefaultVirtualServer(principal.KeyID); ok && vserver.Usable(defVS.Access, principal) {
			defaultSlug = defVS.Slug
			defaultID = defVS.ID
			if defVS.Slug != "" {
				info.DefaultVirtualServer = defVS.Slug
			} else if defVS.ID != "" {
				info.DefaultVirtualServer = defVS.ID
			}
		}

		slugs := make([]string, 0, len(orgCfg.MCP.VirtualServers))
		for slug, rawVS := range orgCfg.MCP.VirtualServers {
			if rawVS != nil {
				slugs = append(slugs, slug)
			}
		}
		sort.Strings(slugs)

		allowedServers := map[string]bool{}
		allowAllOrgServers := false
		for _, slug := range slugs {
			vs, ok := orgCfg.MCPVirtualServer(slug)
			if !ok || !vserver.Usable(vs.Access, principal) {
				continue
			}
			pathSeg := vs.ID
			if pathSeg == "" {
				pathSeg = vs.Slug
			}
			isDefault := (defaultSlug != "" && vs.Slug == defaultSlug) || (defaultID != "" && vs.ID == defaultID)
			info.VirtualServers = append(info.VirtualServers, callerKeyMCPVirtualServer{
				ID:          vs.ID,
				Slug:        vs.Slug,
				Title:       vs.Title,
				Description: vs.Description,
				Endpoint:    endpoint + "/v/" + url.PathEscape(pathSeg),
				Mode:        vs.Mode,
				Default:     isDefault,
			})
			if len(vs.Members) == 0 {
				allowAllOrgServers = true
			} else {
				for _, member := range vs.Members {
					m := strings.TrimSpace(member)
					if m == "*" {
						allowAllOrgServers = true
						continue
					}
					if srvName, _, hasAcct := strings.Cut(m, "@"); hasAcct {
						m = strings.TrimSpace(srvName)
					}
					if m != "" {
						allowedServers[m] = true
					}
				}
			}
		}
		if len(slugs) == 0 && orgCfg.MCP.Access != nil && strings.EqualFold(strings.TrimSpace(orgCfg.MCP.Access.Default), "allow") {
			allowAllOrgServers = true
		}

		serverIDs := make([]string, 0, len(orgCfg.MCP.Servers))
		for srvID := range orgCfg.MCP.Servers {
			serverIDs = append(serverIDs, srvID)
		}
		sort.Strings(serverIDs)
		for _, srvID := range serverIDs {
			srvCfg, ok := orgCfg.MCPServer(srvID)
			if !ok || !srvCfg.Enabled {
				continue
			}
			if !allowAllOrgServers && !allowedServers[srvID] {
				continue
			}
			info.ConnectedApps = append(info.ConnectedApps, callerKeyMCPConnectedApp{
				ServerID:       srvID,
				AppID:          catalogAppIDFromRef(srvCfg.CatalogRef, srvID),
				CredentialMode: srvCfg.CredentialMode,
				Enabled:        srvCfg.Enabled,
			})
		}
		return info
	}

	// Static/fallback MCP server (no org MCP config present).
	staticOrg := ""
	if s.mcp.Registry() != nil {
		staticOrg = s.mcp.Registry().StaticOrg()
	}
	if staticOrg == "" || staticOrg == strings.TrimSpace(orgID) {
		info.Enabled = true
		info.Endpoint = endpoint
	}
	return info
}

// getCallerKeyHandler handles GET /v1/key, returning non-secret metadata,
// limits, expiry, model/tool scopes, managed credit balance, configured
// budget caps, and the spend of the key's budget for the caller's own API key
// or verified TUI session JWT.
func (s *Server) getCallerKeyHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	if tuiKey := auth.BundleTUIPrincipal(r.Context()); tuiKey != nil {
		if !tuiKey.IsActive() {
			models.WriteError(w, models.ErrUnauthorized("TUI session is inactive, expired, or revoked"))
			return
		}
		md := tuiKey.Metadata
		orgID := strings.TrimSpace(md["org_id"])
		userID := strings.TrimSpace(md["user_id"])
		subject, _ := bundleSeatSubject(orgID, userID)
		tier := strings.TrimSpace(md[metaBundleTier])
		isPromo := strings.EqualFold(strings.TrimSpace(md[metaBundlePromo]), "true") || strings.TrimSpace(md[metaBundlePromo]) == "1"
		ageDays, _ := strconv.Atoi(strings.TrimSpace(md["bundle_account_age_days"]))
		var allowedModels []string
		if s.bundlePolicies != nil && tier != "" {
			if pol, err := s.bundlePolicies.Policy(catalog.BundleTier(tier), isPromo, ageDays); err == nil {
				allowedModels = bundleAllowedModelIDs(pol)
			}
		}
		info := callerKeyInfo{
			ID:            tuiKey.ID,
			Name:          tuiKey.Name,
			Owner:         tuiKey.Owner,
			Status:        tuiKey.Status,
			KeyType:       "tui_jwt",
			OrgID:         orgID,
			ExpiresAt:     tuiKey.ExpiresAt,
			IsExpired:     tuiKey.IsExpired(),
			AllowedModels: allowedModels,
			Bundle: &callerKeyBundle{
				Tier:           tier,
				IsPromo:        isPromo,
				PromoExpiresAt: strings.TrimSpace(md[metaBundlePromoExpiresAt]),
				BillingMode:    strings.TrimSpace(md["billing_mode"]),
				Subject:        subject,
				AuthMethod:     "tui_jwt",
				Surface:        redisstate.SurfaceOmegaTUI,
			},
			MCP: s.callerMCPDiscovery(orgID, tuiKey.ID, userID, parseCommaGroups(md["bundle_groups"]), md),
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		json.NewEncoder(w).Encode(map[string]any{
			"object": "api_key",
			"data":   info,
		})
		return
	}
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
		MCP:              s.callerMCPDiscovery(id.OrgID, id.KeyID, id.UserID, nil, key.Metadata),
	}

	if key.IsManaged() {
		balance, known := key.BalanceMicros(), true
		if s.keyHandlers != nil {
			balance, known = s.keyHandlers.balanceMicros(key)
		}
		if known {
			info.Credits = &callerKeyCredits{
				BalanceUSD:    auth.MicrosToUSD(balance),
				BalanceMicros: balance,
			}
		}
	}

	var orgLimits *tenant.RateLimitConfig
	if s.TenantStore != nil && id.OrgID != "" {
		orgCfg := s.TenantStore.Get(id.OrgID)
		if orgCfg != nil {
			orgLimits = orgCfg.RateLimiting
		}
		if orgCfg != nil && orgCfg.Budgets != nil {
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

	info.RateLimits.RPM, info.RateLimits.TPM = ratelimitplugin.LimitsOfKey(s.cfg.RateLimiting, orgLimits, key)
	if info.RateLimits.RPM > 0 || info.RateLimits.TPM > 0 {
		var reset time.Time
		if s.rateLimiter != nil {
			if snap, err := s.rateLimiter.UsageSnapshot(r.Context(), id.OrgID, key); err == nil {
				usage := snap.Keys[key.ID].Usage
				info.RateLimits.UsedRPM = usage.RPM
				info.RateLimits.UsedTPM = usage.TPM
				if info.RateLimits.RPM > 0 {
					info.RateLimits.RemainingRPM = maxInt64(int64(info.RateLimits.RPM)-usage.RPM, 0)
				}
				if info.RateLimits.TPM > 0 {
					info.RateLimits.RemainingTPM = maxInt64(int64(info.RateLimits.TPM)-usage.TPM, 0)
				}
				// One time for both limits: when the later of their windows ends.
				reset = usage.RPMResetAt
				if usage.TPMResetAt.After(reset) {
					reset = usage.TPMResetAt
				}
			}
		}
		info.RateLimits.ResetAt = windowReset(reset, time.Minute)
		info.RateLimits.ResetsAt = info.RateLimits.ResetAt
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
		if cfg := budgets.Keys[cand]; cfg != nil {
			return cand, cfg
		}
	}
	return "", nil
}

func maxInt64(a, b int64) int64 {
	if a > b {
		return a
	}
	return b
}

type canonicalLimitDimension struct {
	Limit     int        `json:"limit"`
	Used      int64      `json:"used"`
	Remaining int64      `json:"remaining"`
	ResetsAt  *time.Time `json:"resets_at,omitempty"`
	InFlight  int64      `json:"in_flight,omitempty"`
}

type canonicalRateLimits struct {
	RPM         canonicalLimitDimension `json:"rpm"`
	TPM         canonicalLimitDimension `json:"tpm"`
	RPS         canonicalLimitDimension `json:"rps"`
	Concurrency canonicalLimitDimension `json:"concurrency"`
}

type canonicalBudget struct {
	Scope           string     `json:"scope"`
	ID              string     `json:"id"`
	Period          string     `json:"period"`
	LimitUSD        float64    `json:"limit_usd"`
	SpentUSD        *float64   `json:"spent_usd,omitempty"`
	RemainingUSD    *float64   `json:"remaining_usd,omitempty"`
	InFlightHoldUSD float64    `json:"in_flight_hold_usd"`
	ResetsAt        *time.Time `json:"resets_at,omitempty"`
}

type canonicalCredits struct {
	Enabled    bool    `json:"enabled"`
	BalanceUSD float64 `json:"balance_usd"`
	Available  bool    `json:"available"`
}

type canonicalLimitsResponse struct {
	Object       string              `json:"object"`
	KeyID        string              `json:"key_id,omitempty"`
	OrgID        string              `json:"org_id,omitempty"`
	AsOf         time.Time           `json:"as_of"`
	RateLimits   canonicalRateLimits `json:"rate_limits"`
	Budgets      []canonicalBudget   `json:"budgets"`
	Credits      *canonicalCredits   `json:"credits,omitempty"`
	AccountPools []any               `json:"account_pools"`
}

// windowReset is when a limit's window ends: at, the end enforcement has for the open
// one, else the next boundary of a window of length.
func windowReset(at time.Time, length time.Duration) *time.Time {
	at = at.UTC()
	if at.IsZero() {
		at = time.Now().UTC().Truncate(length).Add(length)
	}
	return &at
}

func canonicalDimension(limit int, used int64, resetAt time.Time, window time.Duration, inFlight int64) canonicalLimitDimension {
	remaining := int64(limit) - used
	if remaining < 0 {
		remaining = 0
	}
	var resetsAt *time.Time
	if limit > 0 && window > 0 {
		resetsAt = windowReset(resetAt, window)
	}
	return canonicalLimitDimension{Limit: limit, Used: used, Remaining: remaining, ResetsAt: resetsAt, InFlight: inFlight}
}

func canonicalBucketLimits(bucket tenant.RateLimitBucket, usage ratelimitplugin.DimensionUsage) canonicalRateLimits {
	return canonicalRateLimits{
		RPM:         canonicalDimension(bucket.RPM, usage.RPM, usage.RPMResetAt, time.Minute, 0),
		TPM:         canonicalDimension(bucket.TPM, usage.TPM, usage.TPMResetAt, time.Minute, 0),
		RPS:         canonicalDimension(bucket.RPS, usage.RPS, usage.RPSResetAt, time.Second, 0),
		Concurrency: canonicalDimension(bucket.MaxConcurrent, usage.ActiveConcurrent, time.Time{}, 0, usage.ActiveConcurrent),
	}
}

func canonicalBudgetPeriod(cfg *tenant.BudgetsConfig, level *tenant.BudgetLevelConfig) string {
	if level != nil && level.Period != "" {
		return level.Period
	}
	if cfg != nil && cfg.DefaultPeriod != "" {
		return cfg.DefaultPeriod
	}
	return "monthly"
}

func canonicalBudgetReset(period string, now time.Time) *time.Time {
	period = strings.ToLower(strings.TrimSpace(period))
	var reset time.Time
	switch period {
	case "daily":
		reset = time.Date(now.Year(), now.Month(), now.Day()+1, 0, 0, 0, 0, time.UTC)
	case "weekly":
		start := time.Date(now.Year(), now.Month(), now.Day(), 0, 0, 0, 0, time.UTC)
		offset := (int(time.Monday) - int(start.Weekday()) + 7) % 7
		reset = start.AddDate(0, 0, offset)
		if !reset.After(now) {
			reset = reset.AddDate(0, 0, 7)
		}
	case "monthly":
		reset = time.Date(now.Year(), now.Month()+1, 1, 0, 0, 0, 0, time.UTC)
	default:
		return nil
	}
	return &reset
}

func (s *Server) canonicalBudgetRows(orgID string, key *auth.APIKey, now time.Time) []canonicalBudget {
	if s.TenantStore == nil || orgID == "" {
		return []canonicalBudget{}
	}
	orgCfg := s.TenantStore.Get(orgID)
	if orgCfg == nil || orgCfg.Budgets == nil || !orgCfg.Budgets.Enabled {
		return []canonicalBudget{}
	}
	cfg := orgCfg.Budgets
	rows := make([]canonicalBudget, 0, 1+len(cfg.Keys))
	add := func(scope, id, period string, limit float64, spendScope, spendID, model string) {
		if limit < 0 {
			limit = 0
		}
		var spent, remaining *float64
		if model != "" {
			if s.budgetLevelModelSpend != nil {
				if value, known := s.budgetLevelModelSpend(orgID, spendScope, spendID, period, model); known {
					v := value
					left := limit - value
					if left < 0 {
						left = 0
					}
					spent, remaining = &v, &left
				}
			}
		} else if s.budgetLevelSpend != nil {
			if value, known := s.budgetLevelSpend(orgID, spendScope, spendID, period); known {
				v := value
				left := limit - value
				if left < 0 {
					left = 0
				}
				spent, remaining = &v, &left
			}
		}
		rows = append(rows, canonicalBudget{Scope: scope, ID: id, Period: period, LimitUSD: limit, SpentUSD: spent, RemainingUSD: remaining, ResetsAt: canonicalBudgetReset(period, now)})
	}
	if cfg.OrgLimit > 0 {
		period := cfg.OrgPeriod
		if period == "" {
			period = cfg.DefaultPeriod
		}
		if period == "" {
			period = "monthly"
		}
		// Org spend is stored under the empty level key. orgID identifies the
		// organization namespace, but is not the ledger's spend ID.
		add("org", orgID, period, cfg.OrgLimit, "org", "", "")
	}
	if key != nil {
		budgetKey, level := lookupOrgKeyBudget(cfg, key)
		if level != nil {
			period := canonicalBudgetPeriod(cfg, level)
			if level.Limit > 0 {
				add("key", budgetKey, period, level.Limit, "key", budgetKey, "")
			}
			models := make([]string, 0, len(level.PerModel))
			for model := range level.PerModel {
				models = append(models, model)
			}
			sort.Strings(models)
			for _, model := range models {
				// Model caps are nested under the caller's key budget. Query the
				// model-specific key ledger, never the cumulative key total.
				add("model", model, period, level.PerModel[model], "key", budgetKey, model)
			}
		}
	}
	return rows
}

func (s *Server) canonicalLimits(ctx context.Context, orgID string, key *auth.APIKey) canonicalLimitsResponse {
	now := time.Now().UTC()
	result := canonicalLimitsResponse{Object: "gateway.limits", OrgID: orgID, AsOf: now, Budgets: []canonicalBudget{}, AccountPools: []any{}}
	if key != nil {
		result.KeyID = key.ID
	}
	var orgBucket, keyBucket tenant.RateLimitBucket
	var orgUsage, keyUsage ratelimitplugin.DimensionUsage
	var orgRL *tenant.RateLimitConfig
	if s.TenantStore != nil && orgID != "" {
		if cfg := s.TenantStore.Get(orgID); cfg != nil {
			orgRL = cfg.RateLimiting
			if orgRL != nil {
				orgBucket = orgRL.EffectiveOrgBucket()
				if key != nil {
					keyBucket = orgRL.ResolveBucket(tenant.RateLimitScopeKey, key.ID, key.Name, key.KeyPrefix)
				}
			}
		}
	}
	// LimitsOfKey also applies node-global defaults when the tenant has no
	// rate_limiting block, so live key limits never silently become zero.
	if key != nil {
		keyRPM, keyTPM := ratelimitplugin.LimitsOfKey(s.cfg.RateLimiting, orgRL, key)
		keyBucket.RPM, keyBucket.TPM = keyRPM, keyTPM
	}
	if s.rateLimiter != nil {
		if snap, err := s.rateLimiter.UsageSnapshot(ctx, orgID, key); err == nil {
			orgUsage = snap.Org.Usage
			if key != nil {
				keyUsage = snap.Keys[key.ID].Usage
			}
		}
	}
	if key != nil {
		result.RateLimits = canonicalBucketLimits(keyBucket, keyUsage)
	} else {
		result.RateLimits = canonicalBucketLimits(orgBucket, orgUsage)
	}
	if key != nil && key.IsManaged() {
		// Legacy managed keys carry their own prepaid balance. This must take
		// precedence over an organization ledger configured on the server.
		balance := key.BalanceMicros()
		result.Credits = &canonicalCredits{Enabled: true, BalanceUSD: auth.MicrosToUSD(balance), Available: balance > 0}
	} else {
		orgManaged := false
		if s.TenantStore != nil && orgID != "" {
			if orgCfg := s.TenantStore.Get(orgID); orgCfg != nil {
				orgManaged = orgCfg.ManagedModelsEnabled()
			}
		}
		if orgManaged && s.managed.Ledger != nil {
			if account, err := s.managed.Ledger.Account(ctx, orgID); err == nil {
				balance := account.AvailableMicros()
				result.Credits = &canonicalCredits{Enabled: true, BalanceUSD: auth.MicrosToUSD(balance), Available: balance > 0}
			}
		}
	}
	result.Budgets = s.canonicalBudgetRows(orgID, key, now)
	result.AccountPools = s.canonicalAccountPools(orgID, key)
	return result
}

func (s *Server) canonicalAccountPools(orgID string, key *auth.APIKey) []any {
	if s.accountPoolMgr == nil || strings.TrimSpace(orgID) == "" {
		return []any{}
	}
	caller := accountpool.Caller{WorkspaceID: orgID, KeyID: ""}
	if key != nil {
		caller.KeyID = key.ID
		// Owner is an operator label, not an authenticated user principal.
		// Only the trusted user_id metadata may select a personal pool.
		caller.UserID = strings.TrimSpace(key.Metadata["user_id"])
	}
	health, err := s.accountPoolMgr.HealthSummary(caller)
	if err != nil {
		return []any{}
	}
	models, _ := s.accountPoolMgr.ListPoolModels(caller)
	return []any{map[string]any{"health": health, "models": models}}
}

func (s *Server) getCallerLimitsHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	id, key, ok := s.authenticateCallerKey(w, r)
	if !ok {
		return
	}
	payload := s.canonicalLimits(r.Context(), id.OrgID, key)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_ = json.NewEncoder(w).Encode(payload)
}

func (s *Server) adminCanonicalLimitsUsage(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	orgID := strings.TrimSpace(r.URL.Query().Get("org_id"))
	if orgID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_org_id", "org_id path parameter is required"))
		return
	}
	var key *auth.APIKey
	if keyID := strings.TrimSpace(r.URL.Query().Get("key_id")); keyID != "" && s.keyStore != nil {
		key = s.keyStore.Snapshot(s.keyStore.Get(keyID))
		if key == nil {
			models.WriteError(w, models.ErrNotFound("key_not_found", "key_id was not found"))
			return
		}
		if strings.TrimSpace(key.Metadata["org_id"]) != orgID {
			models.WriteError(w, models.ErrForbidden("key_id does not belong to org_id"))
			return
		}
	}
	w.Header().Set("Cache-Control", "no-store")
	payload := s.canonicalLimits(r.Context(), orgID, key)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_ = json.NewEncoder(w).Encode(payload)
}
