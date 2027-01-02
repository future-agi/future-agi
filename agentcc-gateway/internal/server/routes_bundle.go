package server

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"math"
	"net/http"
	"os"
	"sort"
	"strconv"
	"strings"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/httppath"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// BundleModelPoolUsage describes live utilization of one configured model
// allowance within the seat's shared OSS pool (or the Frontier pool).
type BundleModelPoolUsage struct {
	ModelID      string  `json:"model_id"`
	AllowanceUSD float64 `json:"allowance_usd"`
	UsedUSD      float64 `json:"used_usd"`
	UsagePct     float64 `json:"usage_pct"`
	Badge        string  `json:"badge"`
	ZDRVerified  bool    `json:"zdr_verified"`
}

// BundleUsageResponse is the unified wire payload returned by both
// GET /v1/bundle/usage (authenticated caller) and GET /-/bundle/usage (admin).
type BundleUsageResponse struct {
	SchemaVersion              string                                   `json:"schema_version"`
	PoolMode                   string                                   `json:"pool_mode"`
	Scope                      string                                   `json:"scope"`
	PeriodKey                  string                                   `json:"period_key"`
	Subject                    string                                   `json:"subject"`
	OrgID                      string                                   `json:"org_id,omitempty"`
	Model                      string                                   `json:"model,omitempty"`
	PlanTier                   string                                   `json:"plan_tier"`
	TierName                   string                                   `json:"tier_name,omitempty"`
	PromoActive                bool                                     `json:"promo_active"`
	PromoLabel                 string                                   `json:"promo_label,omitempty"`
	PromoExpiresAt             string                                   `json:"promo_expires_at,omitempty"`
	AutoChargeAfterPromo       *bool                                    `json:"auto_charge_after_promo,omitempty"`
	UsagePct                   float64                                  `json:"usage_pct"`
	OSSPoolUsedUnits           int64                                    `json:"oss_pool_used_units"`
	OSSPoolLimitUnits          int64                                    `json:"oss_pool_limit_units"`
	OSSPoolUsagePct            float64                                  `json:"oss_pool_usage_pct"`
	Window5hUsedUnits          int64                                    `json:"window_5h_used_units"`
	Window5hLimitUnits         int64                                    `json:"window_5h_limit_units"`
	Window5hUsedMicros         int64                                    `json:"window_5h_used_micros"`
	Window5hLimitMicros        int64                                    `json:"window_5h_limit_micros"`
	Window5hUsedUSD            float64                                  `json:"window_5h_used_usd"`
	Window5hLimitUSD           float64                                  `json:"window_5h_limit_usd"`
	Window5hPct                *float64                                 `json:"window_5h_pct"`
	Window5hResetsAt           string                                   `json:"window_5h_resets_at"`
	Window5hReqsUsed           int64                                    `json:"window_5h_reqs_used"`
	Window5hReqsLimit          int64                                    `json:"window_5h_reqs_limit"`
	WindowWeeklyUsedUnits      int64                                    `json:"window_weekly_used_units"`
	WindowWeeklyLimitUnits     int64                                    `json:"window_weekly_limit_units"`
	WindowWeeklyUsedMicros     int64                                    `json:"window_weekly_used_micros"`
	WindowWeeklyLimitMicros    int64                                    `json:"window_weekly_limit_micros"`
	WindowWeeklyCOGSUsedMicros int64                                    `json:"window_weekly_cogs_used_micros"`
	WindowWeeklyUsedUSD        float64                                  `json:"window_weekly_used_usd"`
	WindowWeeklyLimitUSD       float64                                  `json:"window_weekly_limit_usd"`
	WindowWeeklyPct            *float64                                 `json:"window_weekly_pct"`
	WindowWeeklyKey            string                                   `json:"window_weekly_key"`
	WindowWeeklyResetsAt       string                                   `json:"window_weekly_resets_at"`
	WindowResetsAt             string                                   `json:"window_resets_at"`
	UsedMicrosByModel          map[string]int64                         `json:"used_micros_by_model"`
	FrontierUsedMicros         int64                                    `json:"frontier_used_micros"`
	DailyRequestsUsed          int64                                    `json:"daily_requests_used"`
	DailyRequestsLimit         int64                                    `json:"daily_requests_limit"`
	ActiveConcurrency          int64                                    `json:"active_concurrency"`
	SlowLaneActive             bool                                     `json:"slow_lane_active"`
	FallbackActive             bool                                     `json:"fallback_active"`
	Revoked                    bool                                     `json:"revoked"`
	PromoFrozen                bool                                     `json:"promo_frozen"`
	ZDRVerified                bool                                     `json:"zdr_verified"`
	ModelTierBadges            []string                                 `json:"model_tier_badges"`
	ModelPools                 []BundleModelPoolUsage                   `json:"model_pools,omitempty"`
	BySurface                  map[string]redisstate.BundleSurfaceUsage `json:"by_surface"`
	ComputedAt                 string                                   `json:"computed_at"`
}

// SetBundleQuotaStore attaches the fail-closed Redis bundle quota store to the
// server and its HTTP handlers.
func (s *Server) SetBundleQuotaStore(store *redisstate.BundleQuotaStore) {
	if s == nil {
		return
	}
	s.bundleQuota = store
	if s.handlers != nil {
		s.handlers.SetBundleQuotaStore(store)
	}
}

// SetBundlePolicyRegistry installs the config-driven tier policy catalog on the
// server, its HTTP handlers, and (when present) the KeyStore's config-driven
// bundle tier priority ranker.
func (s *Server) SetBundlePolicyRegistry(reg *catalog.BundlePolicyRegistry) {
	if s == nil {
		return
	}
	s.bundlePolicies = reg
	if s.handlers != nil {
		s.handlers.SetBundlePolicyRegistry(reg)
	}
	if s.keyStore != nil {
		if reg != nil {
			s.keyStore.SetBundleTierRanker(func(tier string) int {
				return reg.TierPriority(catalog.BundleTier(tier))
			})
		} else {
			s.keyStore.SetBundleTierRanker(nil)
		}
	}
}

// SetBundleResolver installs a custom trusted bundle entitlement resolver on
// the server's handlers.
func (s *Server) SetBundleResolver(fn BundleEntitlementResolver) {
	if s == nil || s.handlers == nil {
		return
	}
	s.handlers.SetBundleResolver(fn)
}

// SetOSSRoutingController installs the runtime-switchable dual-mode OSS routing
// controller on the server and handlers.
func (s *Server) SetOSSRoutingController(ctrl *routing.OSSRoutingController) {
	if s == nil {
		return
	}
	s.ossRouting = ctrl
	if s.handlers != nil {
		s.handlers.SetOSSRoutingController(ctrl)
	}
}

// OSSRoutingController returns the server's live dual-mode OSS controller.
func (s *Server) OSSRoutingController() *routing.OSSRoutingController {
	if s == nil {
		return nil
	}
	return s.ossRouting
}

func buildBundlePolicyRegistry(ob config.OSSBundleConfig) *catalog.BundlePolicyRegistry {
	tiers := ob.Tiers
	if len(tiers) == 0 {
		return nil
	}
	specs := make(map[catalog.BundleTier]catalog.BundleTierPolicySpec, len(tiers))
	for tierID, tc := range tiers {
		t := catalog.BundleTier(strings.ToLower(strings.TrimSpace(tierID)))
		if t == "" {
			continue
		}
		caps := make(map[string]int64, len(tc.ModelMonthlyCapsUSD))
		for m, usd := range tc.ModelMonthlyCapsUSD {
			caps[strings.ToLower(strings.TrimSpace(m))] = int64(math.Round(usd * 1_000_000))
		}
		classes := make([]catalog.BundleModelClass, 0, len(tc.AllowedClasses))
		for _, c := range tc.AllowedClasses {
			c = strings.ToLower(strings.TrimSpace(c))
			if c != "" {
				classes = append(classes, catalog.BundleModelClass(c))
			}
		}
		specs[t] = catalog.BundleTierPolicySpec{
			Tier:                           t,
			DisplayName:                    strings.TrimSpace(tc.DisplayName),
			PriceMicros:                    int64(math.Round(tc.PriceUSD * 1_000_000)),
			IsTasteTier:                    tc.IsTasteTier,
			AllowStaticAPIKey:              tc.AllowStaticAPIKey,
			AllowSlowLane:                  tc.AllowSlowLane,
			SlowLaneWeeklyCapMicros:        int64(math.Round(tc.SlowLaneWeeklyCapUSD * 1_000_000)),
			SlowLaneWeeklyUncapped:         tc.SlowLaneWeeklyUncapped,
			MaxContextTokens:               tc.MaxContextTokens,
			MaxOutputTokens:                tc.MaxOutputTokens,
			SlowFallbackMaxOutput:          tc.SlowFallbackMaxOutput,
			DailyRequestLimit:              tc.DailyRequestLimit,
			Window5hRequestLimit:           tc.Window5hRequestLimit,
			Window5hBps:                    tc.Window5hBps,
			Window5hUncapped:               tc.Window5hUncapped,
			WindowWeeklyBps:                tc.WindowWeeklyBps,
			WeeklyCOGSCapMicros:            int64(math.Round(tc.WeeklyCOGSCapUSD * 1_000_000)),
			WeeklyCOGSUncapped:             tc.WeeklyCOGSUncapped,
			Concurrency:                    tc.Concurrency,
			FrontierPoolMonthlyMicros:      int64(math.Round(tc.FrontierPoolMonthlyUSD * 1_000_000)),
			FrontierWindow5hBps:            tc.FrontierWindow5hBps,
			FrontierWindow5hUncapped:       tc.FrontierWindow5hUncapped,
			FrontierWindowWeeklyBps:        tc.FrontierWindowWeeklyBps,
			FrontierConcurrency:            tc.FrontierConcurrency,
			FrontierRampDays:               tc.FrontierRampDays,
			RampedConcurrency:              tc.RampedConcurrency,
			RampedFrontierWindow5hBps:      tc.RampedFrontierWindow5hBps,
			RampedFrontierWindow5hUncapped: tc.RampedFrontierWindow5hUncapped,
			OSSModelMonthlyCapsMicros:      caps,
			AllowedClasses:                 classes,
			PromoAllowStaticAPIKey:         tc.PromoAllowStaticAPIKey,
			PromoAllowSlowLane:             tc.PromoAllowSlowLane,
			PromoMaxContextTokens:          tc.PromoMaxContextTokens,
			PromoWindow5hBps:               tc.PromoWindow5hBps,
			PromoWindowWeeklyBps:           tc.PromoWindowWeeklyBps,
			PromoWeeklyCOGSCapMicros:       int64(math.Round(tc.PromoWeeklyCOGSCapUSD * 1_000_000)),
			PromoWeeklyCOGSUncapped:        tc.PromoWeeklyCOGSUncapped,
			PromoConcurrency:               tc.PromoConcurrency,
			PromoLabel:                     strings.TrimSpace(tc.PromoLabel),
			AutoChargeAfterPromo:           tc.AutoChargeAfterPromo,
		}
	}
	if len(specs) == 0 {
		return nil
	}
	reg := catalog.NewBundlePolicyRegistry(specs)
	if len(ob.ModelRates) > 0 {
		rates := make(map[string]catalog.BundleModelRateOverride, len(ob.ModelRates))
		for m, rc := range ob.ModelRates {
			rates[m] = catalog.BundleModelRateOverride{
				PromptRateUSD:     rc.PromptRateUSD,
				CompletionRateUSD: rc.CompletionRateUSD,
				CacheReadRateUSD:  rc.CacheReadRateUSD,
				CacheWriteRateUSD: rc.CacheWriteRateUSD,
				ReasoningRateUSD:  rc.ReasoningRateUSD,
			}
		}
		reg.SetModelRateOverrides(rates)
	}
	if len(ob.PromoTranches) > 0 {
		tranches := make([]catalog.BundlePromoTranche, 0, len(ob.PromoTranches))
		for _, tr := range ob.PromoTranches {
			start, err1 := time.Parse(time.RFC3339, strings.TrimSpace(tr.Start))
			end, err2 := time.Parse(time.RFC3339, strings.TrimSpace(tr.End))
			if err1 == nil && err2 == nil && end.After(start) {
				tranches = append(tranches, catalog.BundlePromoTranche{
					ID:    strings.TrimSpace(tr.ID),
					Start: start.UTC(),
					End:   end.UTC(),
				})
			}
		}
		reg.SetPromoTranches(tranches)
	}
	return reg
}

// newProductionBundleResolver wires production entitlement resolution across
// verified fe1/fe1c Console & Eval envelopes AND signed TUI JWT tokens (while
// synced API keys continue through KeyStore metadata lookup).
func (s *Server) tuiJWTSecret(cfg *config.Config) string {
	tuiSecret := ""
	if cfg != nil {
		tuiSecret = strings.TrimSpace(cfg.Routing.OSSBundle.TUIJWTSecret)
	}
	if tuiSecret == "" {
		tuiSecret = strings.TrimSpace(os.Getenv("AGENTCC_TUI_JWT_SECRET"))
	}
	return tuiSecret
}

// isMCPApprovalPollPath reports whether canonical path p matches
// <ep>/approvals/{approval_id} with a single non-empty approval_id segment.
func isMCPApprovalPollPath(ep, p string) bool {
	prefix := ep + "/approvals/"
	if !strings.HasPrefix(p, prefix) {
		return false
	}
	id := strings.TrimPrefix(p, prefix)
	return id != "" && !strings.Contains(id, "/")
}

func bundleRevokedError() *models.APIError {
	return &models.APIError{
		Status:  http.StatusForbidden,
		Type:    models.ErrTypePermission,
		Code:    "bundle_revoked",
		Message: "Bundle entitlement has been revoked",
	}
}

// checkTUISeatAndOrgRevocation enforces fail-closed revocation across token
// family ("fam"), seat ("org:user"), and organization ("org"). Any Redis error
// or missing quota store while bundle auth is active fails closed with 503.
func checkTUISeatAndOrgRevocation(ctx context.Context, quota *redisstate.BundleQuotaStore, active bool, ent BundleEntitlement) *models.APIError {
	if quota == nil {
		if active {
			return bundleQuotaUnavailableError()
		}
		return nil
	}
	if ent.TokenFamilyID != "" {
		revoked, err := quota.IsTUIFamilyRevoked(ctx, ent.TokenFamilyID)
		if err != nil {
			return bundleQuotaUnavailableError()
		}
		if revoked {
			return tuiSessionRevokedError()
		}
	}
	if !ent.SeatMissing && strings.TrimSpace(ent.Subject) != "" {
		revoked, err := quota.IsBundleRevoked(ctx, ent.Subject)
		if err != nil {
			return bundleQuotaUnavailableError()
		}
		if revoked {
			return bundleRevokedError()
		}
	}
	if orgID := strings.TrimSpace(ent.OrgID); orgID != "" {
		revoked, err := quota.IsBundleRevoked(ctx, orgID)
		if err != nil {
			return bundleQuotaUnavailableError()
		}
		if revoked {
			return bundleRevokedError()
		}
	}
	return nil
}

// isConnectorProxyPath reports whether canonical path p matches
// /v1/connectors/{serverId}/proxy with a single non-empty serverId segment.
func isConnectorProxyPath(p string) bool {
	if !strings.HasPrefix(p, "/v1/connectors/") || !strings.HasSuffix(p, "/proxy") {
		return false
	}
	mid := strings.TrimSuffix(strings.TrimPrefix(p, "/v1/connectors/"), "/proxy")
	return mid != "" && !strings.Contains(mid, "/")
}

// isTUIJWTMCPOrToolsPath reports whether rawPath is an MCP, tools discovery/
// execution, or connector-proxy route admitted for verified TUI/CLI login JWTs.
func isTUIJWTMCPOrToolsPath(cfg *config.Config, rawPath string) bool {
	if rawPath == "" {
		return false
	}
	p := httppath.Canonical(rawPath)
	switch p {
	case "/v1/tools", "/v1/tools/search", "/v1/tools/execute":
		return true
	}
	if isConnectorProxyPath(p) {
		return true
	}
	if cfg == nil || cfg.MCP.Enabled {
		ep := "/mcp"
		if cfg != nil {
			ep = httppath.Canonical(mcpEndpoint(cfg))
		}
		if p == ep || p == ep+"/sse" || p == ep+"/messages" || strings.HasPrefix(p, ep+"/v/") || isMCPApprovalPollPath(ep, p) {
			return true
		}
	}
	return false
}

// isTUIJWTAdmittedPath reports whether rawPath accepts an HS256-verified
// Omega TUI / CLI session JWT.
func isTUIJWTAdmittedPath(cfg *config.Config, rawPath string) bool {
	if rawPath == "" {
		return false
	}
	p := httppath.Canonical(rawPath)
	switch p {
	case "/v1/chat/completions", "/v1/messages", "/v1/responses", "/v1/bundle/usage", "/v1/key", "/v1/models":
		return true
	}
	return isTUIJWTMCPOrToolsPath(cfg, p)
}

// tuiJWTAuthMiddleware validates HS256-signed TUI session JWTs on admitted
// bundle routes (inference + CLI read/status + MCP + tools + connector proxy)
// before KeyAuthScoped so TUI/CLI sessions authenticate cleanly even when
// cfg.Auth.Enabled is true (without elevating to delegated privileges). When a
// verified JWT carries a "fam" (token family ID) claim, revocation in Redis
// ({bundle_global}:revoked_tui_fam:<fam>) is enforced immediately with
// fail-closed semantics on Redis error.
func (s *Server) tuiJWTAuthMiddleware(cfg *config.Config) func(http.Handler) http.Handler {
	tuiSecret := s.tuiJWTSecret(cfg)
	return func(next http.Handler) http.Handler {
		if tuiSecret == "" {
			return next
		}
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if authpkg.DelegatedPrincipal(r.Context()) == nil && r.URL != nil && isTUIJWTAdmittedPath(cfg, r.URL.Path) {
				now := time.Now().UTC()
				if s.bundleQuota != nil {
					now = s.bundleQuota.Now()
				}
				if ent, ok, invalidErr := verifyTUIJWTWithReason(r, tuiSecret, now); invalidErr != nil {
					writeBundleEndpointRefusal(w, r, invalidErr)
					return
				} else if ok {
					if ent.TokenFamilyID == "" {
						writeBundleEndpointRefusal(w, r, tuiSessionInvalidError())
						return
					}
					if isTUIJWTMCPOrToolsPath(cfg, r.URL.Path) {
						if ent.SeatMissing || ent.OrgID == "" || ent.UserID == "" {
							writeBundleEndpointRefusal(w, r, tuiSessionInvalidError())
							return
						}
						if strings.EqualFold(strings.TrimSpace(string(ent.Tier)), "inactive") {
							writeBundleEndpointRefusal(w, r, &models.APIError{
								Status:  http.StatusForbidden,
								Type:    models.ErrTypePermission,
								Code:    "bundle_seat_inactive",
								Message: "Model bundle seat is inactive or revoked",
							})
							return
						}
					}
					if revErr := checkTUISeatAndOrgRevocation(r.Context(), s.bundleQuota, s.bundleActive, ent); revErr != nil {
						writeBundleEndpointRefusal(w, r, revErr)
						return
					}
					md := map[string]string{
						"org_id":             ent.OrgID,
						"user_id":            ent.UserID,
						metaBundleTier:       string(ent.Tier),
						metaBundleSeatUserID: ent.UserID,
						"bundle_auth_method": "tui_jwt",
					}
					if ent.IsPromo {
						md[metaBundlePromo] = "true"
					}
					if ent.PromoExpiresAt != "" {
						md[metaBundlePromoExpiresAt] = ent.PromoExpiresAt
					}
					if ent.BillingModeSet {
						md["billing_mode"] = ent.BillingMode.String()
					}
					if ent.AccountAgeDays > 0 {
						md["bundle_account_age_days"] = strconv.Itoa(ent.AccountAgeDays)
					}
					if ent.TokenFamilyID != "" {
						md[metaBundleTokenFamily] = ent.TokenFamilyID
					}
					if len(ent.Groups) > 0 {
						md["bundle_groups"] = strings.Join(ent.Groups, ",")
					}
					var expPtr *time.Time
					if !ent.TokenExpiresAt.IsZero() {
						t := ent.TokenExpiresAt
						expPtr = &t
					}
					principal := &authpkg.APIKey{
						ID:        "tui_" + ent.Subject,
						Name:      "tui-session",
						Owner:     ent.UserID,
						Source:    "tui_jwt",
						Status:    "active",
						ExpiresAt: expPtr,
						Metadata:  md,
					}
					r = r.WithContext(authpkg.WithBundleTUIPrincipal(r.Context(), principal))
				}
			}
			next.ServeHTTP(w, r)
		})
	}
}

func (s *Server) newProductionBundleResolver(cfg *config.Config) BundleEntitlementResolver {
	tuiSecret := s.tuiJWTSecret(cfg)
	return func(r *http.Request, _ *models.RequestContext) (BundleEntitlement, bool) {
		if r == nil {
			return BundleEntitlement{}, false
		}
		// 1. Verified fe1 / fe1c Console or Eval delegated envelope.
		if del := authpkg.DelegatedPrincipal(r.Context()); del != nil {
			md := del.Metadata
			if s.keyStore != nil {
				if stored := s.keyStore.MetadataOf(del); len(stored) > 0 {
					md = stored
				}
				if strings.TrimSpace(md[metaBundleTier]) == "" {
					orgID := strings.TrimSpace(md["org_id"])
					userID := strings.TrimSpace(md["user_id"])
					if seatMD := s.keyStore.BundleSeatMetadata(orgID, userID); len(seatMD) > 0 {
						merged := make(map[string]string, len(seatMD)+len(md))
						for k, v := range seatMD {
							merged[k] = v
						}
						for k, v := range md {
							if v != "" {
								merged[k] = v
							}
						}
						md = merged
					}
				}
			}
			if ent, ok := resolveBundleEntitlementFromMetadata(r, md, true); ok {
				return ent, true
			}
		}
		// 2. Signed TUI session JWT (when configured).
		if tuiSecret != "" {
			now := time.Now().UTC()
			if s.bundleQuota != nil {
				now = s.bundleQuota.Now()
			}
			if ent, ok := verifyTUIJWT(r, tuiSecret, now); ok {
				return ent, true
			}
		}
		return BundleEntitlement{}, false
	}
}

// initBundleRuntime constructs the OSS routing controller (backed by Redis mode
// store when Redis is available), datacenter IP gate, config-driven tier policies,
// production bundle resolver (fe1 Console/Eval + TUI JWT), and fail-closed Redis
// bundle quota store from cfg.Routing.OSSBundle.
func (s *Server) initBundleRuntime(cfg *config.Config, stateRedis *redisstate.Client) {
	if s == nil || cfg == nil {
		return
	}
	ob := cfg.Routing.OSSBundle
	s.bundleActive = true
	s.bundlePromoExpiresAt = strings.TrimSpace(ob.PromoExpiresAt)
	if s.handlers != nil {
		s.handlers.SetBundleEnabled(true)
		s.handlers.SetBundlePromoExpiresAt(s.bundlePromoExpiresAt)
		s.handlers.SetBundleResolver(s.newProductionBundleResolver(cfg))
	}
	if reg := buildBundlePolicyRegistry(ob); reg != nil {
		s.SetBundlePolicyRegistry(reg)
	}

	dcGate, err := catalog.NewDatacenterIPGate(ob.DatacenterCIDRs, nil)
	if err == nil && s.handlers != nil {
		s.handlers.SetDatacenterIPGate(dcGate)
	}

	toTargets := func(src map[string][]config.OSSTargetConfig, dedicated bool) map[string][]routing.OSSTarget {
		out := make(map[string][]routing.OSSTarget, len(src))
		for m, list := range src {
			for _, tc := range list {
				provType := ""
				if pcfg, ok := cfg.Providers[tc.Provider]; ok {
					provType = pcfg.Type
				}
				out[m] = append(out[m], routing.OSSTarget{
					ProviderID:      tc.Provider,
					ProviderType:    provType,
					ModelOverride:   tc.ModelOverride,
					Dedicated:       dedicated,
					ZDRVerified:     tc.ZDRVerified,
					Priority:        tc.Priority,
					Weight:          tc.Weight,
					MaxConcurrent:   tc.MaxConcurrent,
					SaturationRatio: tc.SaturationRatio,
					EvalBatchFill:   tc.EvalBatchFill,
				})
			}
		}
		return out
	}

	var modeStore routing.OSSRoutingModeStore
	if stateRedis != nil {
		modeStore = redisstate.NewOSSRoutingModeStore(stateRedis, cfg.Redis.Prefix)
	}

	ctrl, err := routing.NewOSSRoutingController(routing.OSSRoutingConfig{
		InitialMode:            routing.OSSRoutingMode(strings.TrimSpace(ob.Mode)),
		OffPeakStartHourUTC:    ob.OffPeakStartHourUTC,
		OffPeakEndHourUTC:      ob.OffPeakEndHourUTC,
		FlashFlipMonthlyMicros: int64(math.Round(ob.FlashFlipMonthlyUSD * 1_000_000)),
		FlagshipFlipMicros:     int64(math.Round(ob.FlagshipFlipMonthlyUSD * 1_000_000)),
		DedicatedTargets:       toTargets(ob.DedicatedTargets, true),
		ServerlessTargets:      toTargets(ob.ServerlessTargets, false),
		ModeStore:              modeStore,
	})
	if err == nil {
		s.SetOSSRoutingController(ctrl)
	}

	if stateRedis != nil {
		qCfg := redisstate.BundleQuotaConfig{
			PromoCapMicros:      int64(math.Round(ob.PromoCampaignCapUSD * 1_000_000)),
			TasteCapMicros:      int64(math.Round(ob.TasteCampaignCapUSD * 1_000_000)),
			TasteDailyCapMicros: int64(math.Round(ob.TasteDailyCapUSD * 1_000_000)),
		}
		s.SetBundleQuotaStore(redisstate.NewBundleQuotaStore(stateRedis, cfg.Redis.Prefix, qCfg))
	}
}

// registerBundleRoutes mounts authenticated caller bundle usage readback routes
// on the public API router (only called when cfg.OSSBundleActive() is true).
func (s *Server) registerBundleRoutes(router *Router) {
	router.Handle("GET", "/v1/bundle/usage", s.handleCallerBundleUsage)
}

// registerBundleAdminRoutes registers zero-downtime OSS routing mode flip,
// demand-readiness status, promo freeze, dispute/refund revocation, and
// bundle/campaign usage admin routes (only when cfg.OSSBundleActive() is true).
func (s *Server) registerBundleAdminRoutes(adminRouter *Router) {
	adminRouter.Handle("GET", "/-/oss-routing/status", s.handleOSSRoutingStatus)
	adminRouter.Handle("POST", "/-/oss-routing/mode", s.handleOSSRoutingSetMode)
	adminRouter.Handle("POST", "/-/bundle/freeze", s.handleBundlePromoFreeze)
	adminRouter.Handle("POST", "/-/bundle/revoke", s.handleBundleRevoke)
	adminRouter.Handle("POST", "/-/bundle/campaign-limits", s.handleBundleCampaignLimits)
	adminRouter.Handle("GET", "/-/bundle/usage", s.handleAdminBundleUsage)
	adminRouter.Handle("GET", "/-/bundle/campaign-usage", s.handleAdminBundleCampaignUsage)
}

// handleCallerBundleUsage serves GET /v1/bundle/usage for an authenticated
// caller. Subject, org_id, tier, and promo are resolved strictly from verified
// platform-set metadata — query params like ?subject= or ?org_id= are ALWAYS ignored.
func (s *Server) handleCallerBundleUsage(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	if !s.bundleActive {
		models.WriteError(w, models.ErrNotFound("bundle_disabled", "Bundle usage endpoint is not enabled"))
		return
	}

	ent, ok, apiErr := s.resolveAuthenticatedBundleCaller(r)
	if !ok {
		models.WriteError(w, apiErr)
		return
	}
	if ent.TokenFamilyID != "" {
		if s.bundleQuota == nil {
			models.WriteError(w, bundleQuotaUnavailableError())
			return
		}
		revoked, err := s.bundleQuota.IsTUIFamilyRevoked(r.Context(), ent.TokenFamilyID)
		if err != nil {
			models.WriteError(w, bundleQuotaUnavailableError())
			return
		}
		if revoked {
			models.WriteError(w, tuiSessionRevokedError())
			return
		}
	}
	if ent.SeatMissing || strings.TrimSpace(ent.Subject) == "" {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusForbidden,
			Type:    models.ErrTypePermission,
			Code:    "bundle_seat_required",
			Message: catalog.ErrBundleSeatRequired.Error(),
		})
		return
	}

	if s.bundleQuota == nil {
		models.WriteError(w, bundleQuotaUnavailableError())
		return
	}
	if s.bundlePolicies == nil {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusServiceUnavailable,
			Type:    models.ErrTypeServer,
			Code:    "bundle_tier_unconfigured",
			Message: "Bundle tier policy catalog is not configured",
		})
		return
	}

	pol, err := s.bundlePolicies.Policy(ent.Tier, ent.IsPromo, ent.AccountAgeDays)
	if err != nil {
		models.WriteError(w, &models.APIError{
			Status:  http.StatusServiceUnavailable,
			Type:    models.ErrTypeServer,
			Code:    "bundle_tier_unconfigured",
			Message: "Caller bundle tier is not configured on this gateway",
		})
		return
	}

	filterModel := ""
	if rawModel := strings.TrimSpace(r.URL.Query().Get("model")); rawModel != "" {
		if strings.EqualFold(rawModel, "frontier") {
			if !pol.AllowsFrontier() {
				models.WriteError(w, models.ErrBadRequest("invalid_model", "Frontier pool is not included in caller tier"))
				return
			}
			filterModel = "frontier"
		} else {
			spec, known := catalog.ClassifyBundleModel(rawModel)
			if !known || !pol.AllowsModel(spec) {
				models.WriteError(w, models.ErrBadRequest("invalid_model", "Requested model is not included in caller tier"))
				return
			}
			if spec.Class == catalog.BundleClassFrontier {
				filterModel = "frontier"
			} else {
				filterModel = spec.CanonicalID
			}
		}
	}

	resp, err := s.buildBundleUsageResponse(r.Context(), ent.Subject, ent.OrgID, &pol, string(pol.Tier), pol.IsPromo, ent.PromoExpiresAt, filterModel)
	if err != nil {
		if errors.Is(err, redisstate.ErrInvalidBundleRequest) {
			models.WriteError(w, models.ErrBadRequest("invalid_bundle_query", "Invalid bundle usage query"))
			return
		}
		models.WriteError(w, bundleQuotaUnavailableError())
		return
	}
	writeJSON(w, http.StatusOK, resp)
}

func (s *Server) resolveAuthenticatedBundleCaller(r *http.Request) (BundleEntitlement, bool, *models.APIError) {
	// 1. Verified delegated envelope (Console / Eval internal envelope).
	if del := authpkg.DelegatedPrincipal(r.Context()); del != nil {
		if !del.IsActive() {
			return BundleEntitlement{}, false, models.ErrUnauthorized("Delegated session is inactive, expired, or revoked")
		}
		var md map[string]string
		if s.keyStore != nil {
			md = s.keyStore.MetadataOf(del)
		}
		if md == nil {
			md = del.Metadata
		}
		if strings.TrimSpace(md[metaBundleTier]) == "" && s.keyStore != nil {
			if seatMD := s.keyStore.BundleSeatMetadata(strings.TrimSpace(md["org_id"]), strings.TrimSpace(md["user_id"])); len(seatMD) > 0 {
				merged := make(map[string]string, len(seatMD)+len(md))
				for k, v := range seatMD {
					merged[k] = v
				}
				for k, v := range md {
					if v != "" {
						merged[k] = v
					}
				}
				md = merged
			}
		}
		return entitlementFromPlatformMetadata(r, md, true)
	}

	// 1b. Verified TUI session JWT principal (from tuiJWTAuthMiddleware).
	if tui := authpkg.BundleTUIPrincipal(r.Context()); tui != nil {
		if !tui.IsActive() {
			return BundleEntitlement{}, false, models.ErrUnauthorized("TUI session is inactive, expired, or revoked")
		}
		return entitlementFromPlatformMetadata(r, tui.Metadata, false)
	}

	// 2. Live KeyAuth-authenticated API key verified against live KeyStore.
	if id, ok := middleware.KeyIdentity(r.Context()); ok && id.KeyID != "" && s.keyStore != nil {
		key := s.keyStore.Snapshot(s.keyStore.Get(id.KeyID))
		if key == nil || !key.IsActive() {
			return BundleEntitlement{}, false, models.ErrUnauthorized("API key is inactive, expired, or revoked")
		}
		md := s.keyStore.MetadataOf(key)
		if md == nil {
			md = key.Metadata
		}
		return entitlementFromPlatformMetadata(r, md, false)
	}

	// 3. Trusted injected resolver (e.g. production TUI JWT verifier or test harness).
	if s.handlers != nil && s.handlers.bundleResolver != nil {
		if ent, ok := s.handlers.bundleResolver(r, nil); ok {
			if strings.TrimSpace(string(ent.Tier)) == "" {
				return BundleEntitlement{}, false, &models.APIError{
					Status:  http.StatusForbidden,
					Type:    models.ErrTypePermission,
					Code:    "bundle_not_entitled",
					Message: "Caller is not enrolled in a model bundle tier",
				}
			}
			if strings.TrimSpace(ent.Subject) == "" {
				if subj, err := bundleSeatSubject(ent.OrgID, ent.UserID); err == nil {
					ent.Subject = subj
				} else {
					ent.SeatMissing = true
				}
			}
			return ent, true, nil
		}
	}

	return BundleEntitlement{}, false, models.ErrUnauthorized("A valid API key or session is required")
}

func entitlementFromPlatformMetadata(r *http.Request, md map[string]string, hasFE1 bool) (BundleEntitlement, bool, *models.APIError) {
	ent, ok := resolveBundleEntitlementFromMetadata(r, md, hasFE1)
	if !ok {
		return BundleEntitlement{}, false, &models.APIError{
			Status:  http.StatusForbidden,
			Type:    models.ErrTypePermission,
			Code:    "bundle_not_entitled",
			Message: "API key is not enrolled in a model bundle tier",
		}
	}
	return ent, true, nil
}

// handleAdminBundleUsage serves GET /-/bundle/usage for control-plane & EE
// services (protected by checkAdminAuth).
// Query params: subject, org_id, user_id, tier, promo, promo_expires_at, model, account_age_days.
func (s *Server) handleAdminBundleUsage(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	if s.bundleQuota == nil {
		models.WriteError(w, bundleQuotaUnavailableError())
		return
	}

	q := r.URL.Query()
	subject := strings.TrimSpace(q.Get("subject"))
	orgID := strings.TrimSpace(q.Get("org_id"))
	userID := strings.TrimSpace(q.Get("user_id"))
	if subject == "" && orgID != "" && userID != "" {
		subject = orgID + ":" + userID
	}
	if subject == "" {
		subject = orgID
	}
	if subject == "" {
		models.WriteError(w, models.ErrBadRequest("missing_subject", "Query parameter 'subject' or ('org_id'+'user_id') is required"))
		return
	}

	rawTier := strings.TrimSpace(q.Get("tier"))
	isPromo := parseQueryBool(q.Get("promo"))
	ageDays, _ := strconv.Atoi(strings.TrimSpace(q.Get("account_age_days")))
	if ageDays < 0 {
		ageDays = 0
	}

	filterModel := ""
	if rawModel := strings.TrimSpace(q.Get("model")); rawModel != "" {
		if strings.EqualFold(rawModel, "frontier") {
			filterModel = "frontier"
		} else {
			spec, known := catalog.ClassifyBundleModel(rawModel)
			if !known {
				models.WriteError(w, models.ErrBadRequest("invalid_model", "Unknown bundle model"))
				return
			}
			if spec.Class == catalog.BundleClassFrontier {
				filterModel = "frontier"
			} else {
				filterModel = spec.CanonicalID
			}
		}
	}

	var polPtr *catalog.BundleTierPolicy
	if rawTier != "" && s.bundlePolicies != nil {
		if pol, err := s.bundlePolicies.Policy(catalog.BundleTier(rawTier), isPromo, ageDays); err == nil {
			polPtr = &pol
		}
	}

	promoExpOverride := ""
	if rawExp := strings.TrimSpace(q.Get("promo_expires_at")); rawExp != "" {
		parsedExp, err := time.Parse(time.RFC3339, rawExp)
		if err != nil {
			models.WriteError(w, models.ErrBadRequest("invalid_promo_expires_at", "promo_expires_at must be RFC3339"))
			return
		}
		promoExpOverride = parsedExp.UTC().Format(time.RFC3339)
	}
	resp, err := s.buildBundleUsageResponse(r.Context(), subject, orgID, polPtr, rawTier, isPromo, promoExpOverride, filterModel)
	if err != nil {
		if errors.Is(err, redisstate.ErrInvalidBundleRequest) {
			models.WriteError(w, models.ErrBadRequest("invalid_bundle_query", "Invalid subject or org_id format"))
			return
		}
		models.WriteError(w, bundleQuotaUnavailableError())
		return
	}
	writeJSON(w, http.StatusOK, resp)
}

// handleAdminBundleCampaignUsage serves GET /-/bundle/campaign-usage
// (protected by checkAdminAuth), returning live global campaign metrics.
func (s *Server) handleAdminBundleCampaignUsage(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	if s.bundleQuota == nil {
		models.WriteError(w, bundleQuotaUnavailableError())
		return
	}
	snap, err := s.bundleQuota.CampaignUsageSnapshot(r.Context())
	if err != nil {
		models.WriteError(w, bundleQuotaUnavailableError())
		return
	}
	snap.PromoTranchesConfigured = s.bundlePolicies != nil && len(s.bundlePolicies.PromoTranches()) > 0
	writeJSON(w, http.StatusOK, snap)
}

func (s *Server) buildBundleUsageResponse(
	ctx context.Context,
	subject, orgID string,
	pol *catalog.BundleTierPolicy,
	tierLabel string,
	isPromo bool,
	promoExpOverride string,
	filterModel string,
) (BundleUsageResponse, error) {
	now := s.bundleQuota.ServerTime(ctx)
	promoExpiresAt := ""
	var seatExpTime time.Time
	if isPromo {
		if strings.TrimSpace(promoExpOverride) != "" {
			promoExpiresAt = strings.TrimSpace(promoExpOverride)
		} else if s.bundlePromoExpiresAt != "" {
			promoExpiresAt = s.bundlePromoExpiresAt
		}
		if promoExpiresAt != "" {
			if parsed, perr := time.Parse(time.RFC3339, promoExpiresAt); perr == nil {
				seatExpTime = parsed.UTC()
				promoExpiresAt = seatExpTime.Format(time.RFC3339)
			}
		}
	}
	tranches := s.bundlePolicies.PromoTranches()
	periodKey := catalog.BundlePeriodKeyForSchedule(now, isPromo, tranches)
	weekKey, weekResetsAt := catalog.BundleWeekWindowForScheduleWithExpiry(now, isPromo, tranches, seatExpTime)
	dayKey := now.Format("2006-01-02")

	q := redisstate.BundleUsageQuery{
		Subject:      subject,
		OrgID:        orgID,
		PeriodKey:    periodKey,
		Model:        filterModel,
		WeekKey:      weekKey,
		WeekResetsAt: weekResetsAt,
		DayKey:       dayKey,
	}
	if pol != nil {
		q.OSSPoolWin5hLimitUnits = pol.OSSWindow5hCapUnits()
		q.OSSPoolWeeklyLimitUnits = pol.OSSWindowWeeklyCapUnits()
		q.OSSWeeklyCOGSLimitMicros = pol.WeeklyCOGSCapMicros
		q.Window5hReqsLimit = pol.Window5hRequestLimit
		q.DailyRequestsLimit = pol.DailyRequestLimit
		if pol.FrontierPoolMonthlyMicros > 0 {
			if pol.FrontierWindow5hBps > 0 {
				q.FrontierWin5hLimitMicros = (pol.FrontierPoolMonthlyMicros * pol.FrontierWindow5hBps) / 10000
			}
			if pol.FrontierWindowWeeklyBps > 0 {
				q.FrontierWeeklyLimitMicros = (pol.FrontierPoolMonthlyMicros * pol.FrontierWindowWeeklyBps) / 10000
			}
		}
		if filterModel == "frontier" {
			q.Window5hScope = "frontier"
		} else if filterModel == "" && pol.Window5hBps == 0 && pol.FrontierWindow5hBps > 0 && pol.Window5hRequestLimit == 0 {
			q.Window5hScope = "frontier"
		} else {
			q.Window5hScope = "oss"
		}
	}

	snap, err := s.bundleQuota.UsageSnapshot(ctx, q)
	if err != nil {
		return BundleUsageResponse{}, err
	}

	var modelPools []BundleModelPoolUsage
	maxUsagePct := snap.OSSPoolUsagePct
	if pol != nil {
		keys := make([]string, 0, len(pol.OSSModelMonthlyCapsMicros))
		for m := range pol.OSSModelMonthlyCapsMicros {
			keys = append(keys, m)
		}
		sort.Strings(keys)
		for _, m := range keys {
			capMicros := pol.OSSModelMonthlyCapsMicros[m]
			if capMicros <= 0 {
				continue
			}
			usedMicros := snap.UsedMicrosByModel[m]
			pct := clampRoundPct(usedMicros, capMicros)
			modelPools = append(modelPools, BundleModelPoolUsage{
				ModelID:      m,
				AllowanceUSD: microsToUSD(capMicros),
				UsedUSD:      microsToUSD(usedMicros),
				UsagePct:     pct,
				Badge:        pol.ModelBadge(m, snap.SlowLaneActive),
				ZDRVerified:  true,
			})
		}
		if pol.FrontierPoolMonthlyMicros > 0 {
			pct := clampRoundPct(snap.FrontierUsedMicros, pol.FrontierPoolMonthlyMicros)
			if pct > maxUsagePct {
				maxUsagePct = pct
			}
			modelPools = append(modelPools, BundleModelPoolUsage{
				ModelID:      "frontier",
				AllowanceUSD: microsToUSD(pol.FrontierPoolMonthlyMicros),
				UsedUSD:      microsToUSD(snap.FrontierUsedMicros),
				UsagePct:     pct,
				Badge:        pol.ModelBadge("frontier", snap.SlowLaneActive),
				ZDRVerified:  false,
			})
		}
	}
	if snap.WindowWeeklyPct != nil && *snap.WindowWeeklyPct > maxUsagePct {
		maxUsagePct = *snap.WindowWeeklyPct
	}
	if snap.DailyRequestsLimit > 0 {
		dailyPct := clampRoundPct(snap.DailyRequestsUsed, snap.DailyRequestsLimit)
		if dailyPct > maxUsagePct {
			maxUsagePct = dailyPct
		}
	}
	if len(modelPools) == 0 && snap.Window5hPct != nil && *snap.Window5hPct > maxUsagePct {
		maxUsagePct = *snap.Window5hPct
	}

	windowResetsAt := snap.WindowWeeklyResetsAt
	if snap.Window5hPct != nil && snap.Window5hResetsAt != "" {
		windowResetsAt = snap.Window5hResetsAt
	}

	badges := []string{}
	tierName := ""
	promoLabel := ""
	var autoChargeAfterPromo *bool
	zdrVerified := false
	if pol != nil {
		badges = pol.TierBadges(snap.SlowLaneActive)
		tierName = pol.DisplayName
		if isPromo {
			promoLabel = pol.PromoLabel
			autoChargeAfterPromo = pol.AutoChargeAfterPromo
		}
		zdrVerified = pol.HasOSSPool()
	}

	return BundleUsageResponse{
		SchemaVersion:              "omega-bundle-status/v1",
		PoolMode:                   "shared_weighted",
		Scope:                      "per_seat",
		PeriodKey:                  snap.PeriodKey,
		Subject:                    subject,
		OrgID:                      orgID,
		Model:                      filterModel,
		PlanTier:                   tierLabel,
		TierName:                   tierName,
		PromoActive:                isPromo,
		PromoLabel:                 promoLabel,
		PromoExpiresAt:             promoExpiresAt,
		AutoChargeAfterPromo:       autoChargeAfterPromo,
		UsagePct:                   maxUsagePct,
		OSSPoolUsedUnits:           snap.OSSPoolUsedUnits,
		OSSPoolLimitUnits:          snap.OSSPoolLimitUnits,
		OSSPoolUsagePct:            snap.OSSPoolUsagePct,
		Window5hUsedUnits:          snap.Window5hUsedUnits,
		Window5hLimitUnits:         snap.Window5hLimitUnits,
		Window5hUsedMicros:         snap.Window5hUsedMicros,
		Window5hLimitMicros:        snap.Window5hLimitMicros,
		Window5hUsedUSD:            microsToUSD(snap.Window5hUsedMicros),
		Window5hLimitUSD:           microsToUSD(snap.Window5hLimitMicros),
		Window5hPct:                snap.Window5hPct,
		Window5hResetsAt:           snap.Window5hResetsAt,
		Window5hReqsUsed:           snap.Window5hReqsUsed,
		Window5hReqsLimit:          snap.Window5hReqsLimit,
		WindowWeeklyUsedUnits:      snap.WindowWeeklyUsedUnits,
		WindowWeeklyLimitUnits:     snap.WindowWeeklyLimitUnits,
		WindowWeeklyUsedMicros:     snap.WindowWeeklyUsedMicros,
		WindowWeeklyLimitMicros:    snap.WindowWeeklyLimitMicros,
		WindowWeeklyCOGSUsedMicros: snap.WindowWeeklyCOGSUsedMicros,
		WindowWeeklyUsedUSD:        microsToUSD(snap.WindowWeeklyUsedMicros),
		WindowWeeklyLimitUSD:       microsToUSD(snap.WindowWeeklyLimitMicros),
		WindowWeeklyPct:            snap.WindowWeeklyPct,
		WindowWeeklyKey:            snap.WindowWeeklyKey,
		WindowWeeklyResetsAt:       snap.WindowWeeklyResetsAt,
		WindowResetsAt:             windowResetsAt,
		UsedMicrosByModel:          snap.UsedMicrosByModel,
		FrontierUsedMicros:         snap.FrontierUsedMicros,
		DailyRequestsUsed:          snap.DailyRequestsUsed,
		DailyRequestsLimit:         snap.DailyRequestsLimit,
		ActiveConcurrency:          snap.ActiveConcurrency,
		SlowLaneActive:             snap.SlowLaneActive,
		FallbackActive:             snap.SlowLaneActive,
		Revoked:                    snap.Revoked,
		PromoFrozen:                snap.PromoFrozen,
		ZDRVerified:                zdrVerified,
		ModelTierBadges:            badges,
		ModelPools:                 modelPools,
		BySurface:                  snap.BySurface,
		ComputedAt:                 snap.ComputedAt,
	}, nil
}

func microsToUSD(micros int64) float64 {
	return math.Round(float64(micros)/1_000_000*1_000_000) / 1_000_000
}

func clampRoundPct(used, limit int64) float64 {
	if limit <= 0 || used <= 0 {
		return 0
	}
	pct := (float64(used) / float64(limit)) * 100.0
	if pct > 100.0 {
		pct = 100.0
	}
	return math.Round(pct*100) / 100
}

func parseQueryBool(v string) bool {
	switch strings.ToLower(strings.TrimSpace(v)) {
	case "1", "true", "yes", "on":
		return true
	default:
		return false
	}
}

func (s *Server) handleOSSRoutingStatus(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	if s.ossRouting == nil {
		writeJSON(w, http.StatusOK, routing.OSSRoutingSnapshot{Mode: routing.OSSRoutingModeServerless})
		return
	}
	writeJSON(w, http.StatusOK, s.ossRouting.Snapshot())
}

func (s *Server) handleOSSRoutingSetMode(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	if s.ossRouting == nil {
		models.WriteError(w, models.ErrNotFound("oss_routing_unavailable", "OSS routing controller is not initialized"))
		return
	}
	var req struct {
		Mode   string `json:"mode"`
		Reason string `json:"reason"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON body"))
		return
	}
	snap, err := s.ossRouting.SetMode(routing.OSSRoutingMode(strings.TrimSpace(req.Mode)), req.Reason)
	if err != nil {
		if errors.Is(err, routing.ErrInvalidOSSRoutingMode) {
			models.WriteError(w, models.ErrBadRequest("invalid_oss_routing_mode", err.Error()))
			return
		}
		models.WriteError(w, &models.APIError{
			Status:  http.StatusServiceUnavailable,
			Type:    models.ErrTypeServer,
			Code:    "oss_routing_mode_persist_failed",
			Message: err.Error(),
		})
		return
	}
	writeJSON(w, http.StatusOK, snap)
}

func (s *Server) handleBundlePromoFreeze(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	if s.bundleQuota == nil {
		models.WriteError(w, bundleQuotaUnavailableError())
		return
	}
	var req struct {
		Frozen bool   `json:"frozen"`
		Reason string `json:"reason"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON body"))
		return
	}
	if err := s.bundleQuota.SetPromoFreeze(r.Context(), req.Frozen, req.Reason); err != nil {
		models.WriteError(w, bundleQuotaUnavailableError())
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"frozen": req.Frozen,
		"reason": req.Reason,
	})
}

const maxBundleCampaignCapUSD = 10_000_000

// handleBundleCampaignLimits handles POST /-/bundle/campaign-limits behind
// checkAdminAuth so operators can raise or reset global promotional/taste caps
// and extend campaign expiry live in Redis without restarting the gateway.
func (s *Server) handleBundleCampaignLimits(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	if s.bundleQuota == nil {
		models.WriteError(w, bundleQuotaUnavailableError())
		return
	}
	var req struct {
		PromoCapUSD       *float64 `json:"promo_cap_usd"`
		TasteCapUSD       *float64 `json:"taste_cap_usd"`
		TasteDailyCapUSD  *float64 `json:"taste_daily_cap_usd"`
		MaxCombinedCapUSD *float64 `json:"max_combined_cap_usd"`
		PromoExpiresAt    *string  `json:"promo_expires_at"`
		Reset             bool     `json:"reset"`
		Reason            string   `json:"reason"`
	}
	dec := json.NewDecoder(io.LimitReader(r.Body, 1<<20))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&req); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON: "+models.DescribeJSONError(err)))
		return
	}
	if err := dec.Decode(&struct{}{}); err != io.EOF {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Unexpected trailing content in JSON body"))
		return
	}

	usdToMicros := func(name string, v *float64) (*int64, *models.APIError) {
		if v == nil {
			return nil, nil
		}
		if math.IsNaN(*v) || math.IsInf(*v, 0) || *v <= 0 || *v > maxBundleCampaignCapUSD {
			return nil, models.ErrBadRequest("invalid_campaign_limit", name+" must be a finite number > 0 and <= 10000000")
		}
		micros := int64(math.Round(*v * 1_000_000))
		if micros <= 0 || micros > redisstate.MaxCampaignCapMicros {
			return nil, models.ErrBadRequest("invalid_campaign_limit", name+" must resolve to a positive micro amount <= 10000000000000")
		}
		return &micros, nil
	}
	promoMicros, apiErr := usdToMicros("promo_cap_usd", req.PromoCapUSD)
	if apiErr != nil {
		models.WriteError(w, apiErr)
		return
	}
	tasteMicros, apiErr := usdToMicros("taste_cap_usd", req.TasteCapUSD)
	if apiErr != nil {
		models.WriteError(w, apiErr)
		return
	}
	tasteDailyMicros, apiErr := usdToMicros("taste_daily_cap_usd", req.TasteDailyCapUSD)
	if apiErr != nil {
		models.WriteError(w, apiErr)
		return
	}
	maxCombinedMicros, apiErr := usdToMicros("max_combined_cap_usd", req.MaxCombinedCapUSD)
	if apiErr != nil {
		models.WriteError(w, apiErr)
		return
	}
	var promoExpUnix *int64
	if req.PromoExpiresAt != nil {
		if s.bundlePolicies == nil || len(s.bundlePolicies.PromoTranches()) == 0 {
			models.WriteError(w, models.ErrBadRequest("promo_tranches_required", "promo_expires_at override requires configured promo_tranches schedule"))
			return
		}
		raw := strings.TrimSpace(*req.PromoExpiresAt)
		if raw == "" {
			models.WriteError(w, models.ErrBadRequest("invalid_promo_expires_at", "promo_expires_at must be a non-empty RFC3339 timestamp"))
			return
		}
		parsed, err := time.Parse(time.RFC3339, raw)
		if err != nil {
			models.WriteError(w, models.ErrBadRequest("invalid_promo_expires_at", "promo_expires_at must be RFC3339"))
			return
		}
		unix := parsed.UTC().Unix()
		promoExpUnix = &unix
	}

	update := redisstate.BundleCampaignLimitsUpdate{
		PromoCapMicros:       promoMicros,
		TasteCapMicros:       tasteMicros,
		TasteDailyCapMicros:  tasteDailyMicros,
		MaxCombinedCapMicros: maxCombinedMicros,
		PromoExpiresAtUnix:   promoExpUnix,
		Reset:                req.Reset,
		Reason:               req.Reason,
	}
	snap, err := s.bundleQuota.SetCampaignLimits(r.Context(), update)
	if err != nil {
		if errors.Is(err, redisstate.ErrInvalidBundleRequest) {
			models.WriteError(w, models.ErrBadRequest("invalid_campaign_limit", err.Error()))
			return
		}
		models.WriteError(w, bundleQuotaUnavailableError())
		return
	}
	snap.PromoTranchesConfigured = s.bundlePolicies != nil && len(s.bundlePolicies.PromoTranches()) > 0
	writeJSON(w, http.StatusOK, snap)
}

// handleBundleRevoke handles POST /-/bundle/revoke behind checkAdminAuth so
// control-plane services can push instant payment-dispute/refund seat/org
// revocations AND immediate TUI token family ("fam")
// revocations over authenticated HTTP without sharing Redis DBs.
func (s *Server) handleBundleRevoke(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}
	if s.bundleQuota == nil {
		models.WriteError(w, bundleQuotaUnavailableError())
		return
	}
	var req struct {
		OrgID       string `json:"org_id"`
		UserID      string `json:"user_id"`
		Subject     string `json:"subject"`
		FamilyID    string `json:"family_id"`
		TTLSeconds  int    `json:"ttl_seconds"`
		Revoked     *bool  `json:"revoked"`
		Reason      string `json:"reason"`
		UpdatedAtMs int64  `json:"updated_at_ms"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_json", "Invalid JSON body"))
		return
	}
	if req.UpdatedAtMs < 0 {
		models.WriteError(w, models.ErrBadRequest("invalid_updated_at_ms", "updated_at_ms must be non-negative"))
		return
	}
	revoked := true
	if req.Revoked != nil {
		revoked = *req.Revoked
	}
	target := strings.TrimSpace(req.Subject)
	if target == "" {
		orgID := strings.TrimSpace(req.OrgID)
		userID := strings.TrimSpace(req.UserID)
		if orgID != "" && userID != "" {
			target = orgID + ":" + userID
		} else if orgID != "" {
			target = orgID
		}
	}
	familyID := strings.TrimSpace(req.FamilyID)
	if target == "" && familyID == "" {
		models.WriteError(w, models.ErrBadRequest("missing_subject", "One of 'family_id', 'subject', ('org_id'+'user_id'), or 'org_id' is required"))
		return
	}
	resp := map[string]any{
		"revoked": revoked,
		"reason":  req.Reason,
	}
	if target != "" {
		applied, err := s.bundleQuota.SetBundleRevokedVersioned(r.Context(), target, revoked, req.Reason, req.UpdatedAtMs)
		if err != nil {
			if errors.Is(err, redisstate.ErrInvalidBundleRequest) {
				models.WriteError(w, models.ErrBadRequest("invalid_subject", "Invalid revocation subject or org_id"))
				return
			}
			models.WriteError(w, bundleQuotaUnavailableError())
			return
		}
		resp["target"] = target
		resp["applied"] = applied
	}
	if familyID != "" {
		ttl := redisstate.DefaultTUIFamilyRevokeTTL
		if req.TTLSeconds > 0 {
			ttl = time.Duration(req.TTLSeconds) * time.Second
			if ttl > redisstate.MaxTUIFamilyRevokeTTL {
				ttl = redisstate.MaxTUIFamilyRevokeTTL
			}
		}
		if err := s.bundleQuota.SetTUIFamilyRevoked(r.Context(), familyID, revoked, ttl, req.Reason); err != nil {
			if errors.Is(err, redisstate.ErrInvalidBundleRequest) {
				models.WriteError(w, models.ErrBadRequest("invalid_family_id", "Invalid revocation family_id"))
				return
			}
			models.WriteError(w, bundleQuotaUnavailableError())
			return
		}
		resp["family_id"] = familyID
		if revoked {
			resp["ttl_seconds"] = int(ttl.Seconds())
		}
	}
	writeJSON(w, http.StatusOK, resp)
}
