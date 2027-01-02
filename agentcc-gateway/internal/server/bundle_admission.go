package server

import (
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/routerbilling"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tokenizer"
)

const (
	headerOmegaSurface           = "X-Omega-Surface"
	headerOmegaSessionID         = "X-Omega-Session-Id"
	headerOmegaEvalFlex          = "X-Omega-Eval-Flex"
	headerOmegaBundleTier        = "X-Omega-Bundle-Tier"
	headerOmegaBundleFunding     = "X-Omega-Bundle-Funding"
	headerOmegaBundle5hPct       = "X-Omega-Bundle-5h-Pct"
	headerOmegaBundle5hReset     = "X-Omega-Bundle-5h-Reset"
	headerOmegaBundleWeeklyPct   = "X-Omega-Bundle-Weekly-Pct"
	headerOmegaBundleWeeklyReset = "X-Omega-Bundle-Weekly-Reset"

	metaBundleTier                   = "bundle_tier"
	metaBundlePromo                  = "bundle_promo"
	metaBundlePromoExpiresAt         = "bundle_promo_expires_at"
	metaBundleSeatUserID             = "bundle_seat_user_id"
	metaBundleFundingSource          = models.MetadataKeyBundleFundingSource
	metaBundleZDR                    = models.MetadataKeyBundleZDR
	metaBundleNonce                  = "bundle_nonce"
	metaBundleSubject                = "bundle_subject"
	metaBundleModel                  = "bundle_model"
	metaBundleSurface                = "bundle_surface"
	metaBundleHoldMicros             = "bundle_hold_micros"
	metaBundleHoldUnits              = "bundle_hold_units"
	metaBundleCampaignHold           = "bundle_campaign_hold_micros"
	metaBundleSlowLane               = "bundle_slow_lane"
	metaBundleOffPeak                = "bundle_off_peak"
	metaBundleEvalFlex               = "bundle_eval_flex"
	metaBundleBillingMode            = "bundle_billing_mode"
	metaBundleOSSRoutingMode         = "bundle_oss_routing_mode"
	metaBundleOSSSpillover           = "bundle_oss_spillover"
	metaBundleTokenFamily            = "bundle_token_family"
	metaBundleDispatchedWithoutUsage = "bundle_dispatched_without_usage"
)

func markBundleDispatchedWithoutUsage(rc *models.RequestContext) {
	if rc == nil || !models.BundleFunded(rc) {
		return
	}
	rc.SetMetadata(metaBundleDispatchedWithoutUsage, "true")
}

func bundleDispatchedWithoutUsage(rc *models.RequestContext) bool {
	return rc != nil && rc.Metadata[metaBundleDispatchedWithoutUsage] == "true"
}

// BundleEntitlement describes the authenticated per-seat bundle entitlement for
// a request. It is derived strictly from platform-controlled credentials
// (control-plane synced API key metadata, verified TUI JWT, or platform-signed
// fe1 envelope), NEVER from untrusted caller metadata or raw request headers.
type BundleEntitlement struct {
	Subject                string // canonical per-seat key: "org_id:user_id"
	OrgID                  string
	UserID                 string
	SeatMissing            bool // true if bundle-entitled caller lacks org_id or user_id seat attribution
	Tier                   catalog.BundleTier
	IsPromo                bool
	PromoExpiresAt         string    // RFC3339 override from synced seat metadata
	AuthMethod             string    // "static_api_key", "tui_jwt", "fe1_envelope"
	Surface                string    // "omega_tui", "omega_console", "omega_eval", "api"
	TokenFamilyID          string    // required TUI JWT "fam" claim for instant family revocation
	TokenExpiresAt         time.Time // optional TUI JWT "exp" timestamp
	ClientIP               string
	ClientASN              uint32
	HasVerifiedFE1Envelope bool
	BillingMode            keyscope.BillingMode
	BillingModeSet         bool
	AccountAgeDays         int
	EvalFlex               bool
	Interactive            bool
	Groups                 []string
}

func tuiSessionRevokedError() *models.APIError {
	return &models.APIError{
		Status:  http.StatusUnauthorized,
		Type:    models.ErrTypeAuthentication,
		Code:    "tui_session_revoked",
		Message: "TUI session has been revoked; please sign in again",
	}
}

func tuiSessionInvalidError() *models.APIError {
	return &models.APIError{
		Status:  http.StatusUnauthorized,
		Type:    models.ErrTypeAuthentication,
		Code:    "tui_session_invalid",
		Message: "TUI session token is missing required token family (fam) claim",
	}
}

// BundleEntitlementResolver resolves a request's trusted bundle entitlement,
// returning (entitlement, true) when the caller is on a bundle tier.
type BundleEntitlementResolver func(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool)

// SetBundleEnabled toggles hosted/EE model-bundle admission on handlers.
func (h *Handlers) SetBundleEnabled(enabled bool) {
	if h != nil {
		h.bundleEnabled = enabled
	}
}

// SetBundlePolicyRegistry installs the config-driven tier policy registry.
func (h *Handlers) SetBundlePolicyRegistry(reg *catalog.BundlePolicyRegistry) {
	if h != nil {
		h.bundlePolicies = reg
	}
}

// SetBundlePromoExpiresAt configures the default promotional expiry timestamp
// (RFC3339) enforced inside Redis Lua via Redis TIME when per-seat metadata
// does not specify an override.
func (h *Handlers) SetBundlePromoExpiresAt(expiresAt string) {
	if h != nil {
		h.bundlePromoExpiresAt = strings.TrimSpace(expiresAt)
	}
}

// SetBundleQuotaStore installs the fail-closed Redis Lua bundle quota store.
func (h *Handlers) SetBundleQuotaStore(store *redisstate.BundleQuotaStore) {
	if h != nil {
		h.bundleQuota = store
	}
}

// SetOSSRoutingController installs the runtime-switchable OSS routing controller.
func (h *Handlers) SetOSSRoutingController(ctrl *routing.OSSRoutingController) {
	if h != nil {
		h.ossRouting = ctrl
	}
}

// SetDatacenterIPGate installs the datacenter ASN/CIDR gate for free TUI tokens.
func (h *Handlers) SetDatacenterIPGate(gate *catalog.DatacenterIPGate) {
	if h != nil {
		h.dcIPGate = gate
	}
}

// SetBundleResolver installs a custom trusted entitlement resolver (e.g. from
// verified TUI JWT claims, verified fe1 envelopes, or test fixtures).
func (h *Handlers) SetBundleResolver(fn BundleEntitlementResolver) {
	if h != nil {
		h.bundleResolver = fn
	}
}

// bundleSeatSubject builds the strict per-seat quota subject "<org_id>:<user_id>".
// Fails closed if either orgID or userID is missing or "-" so an org-only key
// can NEVER share or multiply seats silently.
func bundleSeatSubject(orgID, userID string) (string, error) {
	o := strings.TrimSpace(orgID)
	u := strings.TrimSpace(userID)
	if o == "" || o == "-" || u == "" || u == "-" {
		return "", catalog.ErrBundleSeatRequired
	}
	return o + ":" + u, nil
}

// bundleHoldTTL returns a hold/lease TTL guaranteed >= max(max_request_timeout + 60s, 6m)
// so long streaming or reasoning requests never have their holds swept mid-flight.
func (h *Handlers) bundleHoldTTL() time.Duration {
	ttl := redisstate.DefaultBundleHoldTTL
	if h != nil && h.maxTimeout > 0 {
		if candidate := h.maxTimeout + 60*time.Second; candidate > ttl {
			ttl = candidate
		}
	}
	return ttl
}

// resolveDelegatedSurfaceAndFlex derives trusted surface and eval-flex flags
// strictly from verified fe1 / fe1c grant claims (never from raw untrusted headers).
func resolveDelegatedSurfaceAndFlex(ctx context.Context, r *http.Request) (surface string, evalFlex bool) {
	surface = redisstate.SurfaceOmegaConsole
	if _, claims, ok := authpkg.DelegatedGrant(ctx); ok {
		kind := strings.ToLower(strings.TrimSpace(claims.Kind))
		scope := strings.ToLower(strings.TrimSpace(claims.Scope))
		if strings.Contains(kind, "eval") || strings.Contains(scope, "eval") {
			surface = redisstate.SurfaceOmegaEval
			if strings.Contains(kind, "flex") || strings.Contains(scope, "flex") {
				evalFlex = true
			}
			// Platform-signed fe1 eval envelope may also opt into flex via internal hop header.
			if r != nil && strings.TrimSpace(r.Header.Get(headerOmegaEvalFlex)) == "1" {
				evalFlex = true
			}
		} else if r != nil {
			if raw := strings.TrimSpace(r.Header.Get(headerOmegaSurface)); raw != "" {
				// Non-eval fe1 envelopes may narrow console/api surface, never escalate to omega_eval.
				if normalized := redisstate.NormalizeBundleSurface(raw); normalized != redisstate.SurfaceOmegaEval {
					surface = normalized
				}
			}
		}
	}
	return surface, evalFlex
}

// isBundleEnrolledKeyMetadata mirrors futureagi/agentcc/services/key_metadata.py
// (is_bundle_enrolled_key_metadata): returns true only when a static key's
// metadata explicitly opts into model-bundle sync via non-reserved markers.
func isBundleEnrolledKeyMetadata(md map[string]string) bool {
	if len(md) == 0 {
		return false
	}
	switch strings.ToLower(strings.TrimSpace(md["use_model_bundle"])) {
	case "1", "true", "yes", "on":
		return true
	}
	switch strings.ToLower(strings.TrimSpace(md["purpose"])) {
	case "model_bundle", "oss_bundle":
		return true
	}
	switch strings.ToLower(strings.TrimSpace(md["surface"])) {
	case "omega_tui", "omega_console", "omega_eval":
		return true
	}
	return false
}

// resolveBundleEntitlementFromMetadata builds a BundleEntitlement from trusted
// server-minted key metadata and/or a verified platform-signed fe1 envelope.
// Raw untrusted X-Omega-Surface and X-Omega-Eval-Flex headers are ALWAYS ignored
// unless backed by hasFE1 or explicit server-minted key metadata.
func resolveBundleEntitlementFromMetadata(r *http.Request, md map[string]string, hasFE1 bool) (BundleEntitlement, bool) {
	if len(md) == 0 {
		return BundleEntitlement{}, false
	}
	rawTier := strings.TrimSpace(md[metaBundleTier])
	if rawTier == "" {
		// Newly opted-in static keys fail closed as inactive until control-plane
		// sync attaches authoritative bundle_tier metadata (never silently bill wallet).
		// Legacy keys without opt-in markers remain untouched (return false).
		if hasFE1 || !isBundleEnrolledKeyMetadata(md) {
			return BundleEntitlement{}, false
		}
		surface := redisstate.SurfaceAPI
		if serverSurf := strings.TrimSpace(md["bundle_surface"]); serverSurf != "" {
			surface = redisstate.NormalizeBundleSurface(serverSurf)
		} else if optInSurf := strings.TrimSpace(md["surface"]); optInSurf != "" {
			surface = redisstate.NormalizeBundleSurface(optInSurf)
		}
		orgID := strings.TrimSpace(md["org_id"])
		userID := strings.TrimSpace(md[metaBundleSeatUserID])
		if userID == "" {
			userID = strings.TrimSpace(md["user_id"])
		}
		subject, seatErr := bundleSeatSubject(orgID, userID)
		clientIP := ""
		if r != nil {
			clientIP = middleware.ClientIP(r)
		}
		bmBundleOnly, bmSet := keyscope.ParseBillingMode(map[string]string{keyscope.MetaBillingMode: keyscope.BillingModeBundleOnly})
		return BundleEntitlement{
			Subject:        subject,
			OrgID:          orgID,
			UserID:         userID,
			SeatMissing:    seatErr != nil,
			Tier:           catalog.BundleTier("inactive"),
			AuthMethod:     "static_api_key",
			Surface:        surface,
			ClientIP:       clientIP,
			BillingMode:    bmBundleOnly,
			BillingModeSet: bmSet,
		}, true
	}

	bm, bmSet := keyscope.ParseBillingMode(md)
	isPromo := strings.EqualFold(strings.TrimSpace(md[metaBundlePromo]), "true") || md[metaBundlePromo] == "1"
	promoExp := strings.TrimSpace(md[metaBundlePromoExpiresAt])
	ageDays, _ := strconv.Atoi(strings.TrimSpace(md["bundle_account_age_days"]))

	authMethod := "static_api_key"
	if hasFE1 {
		authMethod = "fe1_envelope"
	} else if r != nil && authpkg.BundleTUIPrincipal(r.Context()) != nil {
		// Only trust tui_jwt when authenticated by the HMAC-verified TUI JWT
		// middleware — NEVER trust bundle_auth_method from key metadata.
		authMethod = "tui_jwt"
	}

	// Derive Surface and EvalFlex strictly from verified fe1 envelope OR
	// server-minted key metadata — NEVER from untrusted caller headers!
	surface := redisstate.SurfaceAPI
	evalFlex := false
	if hasFE1 && r != nil {
		surface, evalFlex = resolveDelegatedSurfaceAndFlex(r.Context(), r)
	} else {
		if serverSurf := strings.TrimSpace(md["bundle_surface"]); serverSurf != "" {
			surface = redisstate.NormalizeBundleSurface(serverSurf)
		} else if authMethod == "tui_jwt" {
			surface = redisstate.SurfaceOmegaTUI
		}
		if strings.EqualFold(strings.TrimSpace(md["bundle_eval_flex"]), "true") || md["bundle_eval_flex"] == "1" {
			evalFlex = true
		} else if strings.EqualFold(strings.TrimSpace(md["bundle_eval_eligible"]), "true") &&
			r != nil && strings.TrimSpace(r.Header.Get(headerOmegaEvalFlex)) == "1" {
			evalFlex = true
		}
	}

	// Interactive slow-lane fallback is strictly restricted to verified TUI JWT
	// sessions or verified fe1 Console envelopes — raw static API keys cannot
	// forge X-Omega-Surface: omega_tui to unlock slow-lane fallback.
	interactive := authMethod == "tui_jwt" || hasFE1

	orgID := strings.TrimSpace(md["org_id"])
	userID := strings.TrimSpace(md[metaBundleSeatUserID])
	if userID == "" {
		userID = strings.TrimSpace(md["user_id"])
	}
	subject, seatErr := bundleSeatSubject(orgID, userID)

	clientIP := ""
	if r != nil {
		clientIP = middleware.ClientIP(r)
	}
	return BundleEntitlement{
		Subject:                subject,
		OrgID:                  orgID,
		UserID:                 userID,
		SeatMissing:            seatErr != nil,
		Tier:                   catalog.BundleTier(rawTier),
		IsPromo:                isPromo,
		PromoExpiresAt:         promoExp,
		AuthMethod:             authMethod,
		Surface:                surface,
		ClientIP:               clientIP,
		HasVerifiedFE1Envelope: hasFE1,
		BillingMode:            bm,
		BillingModeSet:         bmSet,
		AccountAgeDays:         ageDays,
		EvalFlex:               evalFlex,
		Interactive:            interactive,
	}, true
}

// resolveBundleEntitlement derives the caller's trusted bundle entitlement from
// either an injected trusted resolver (production TUI JWT + fe1 resolver or test
// fixture) or the authenticated API key's reserved platform-set metadata.
// Untrusted request headers/metadata can NEVER grant a tier, spoof surface,
// enable eval-flex, or widen billing_mode.
func (h *Handlers) resolveBundleEntitlement(r *http.Request, rc *models.RequestContext) (BundleEntitlement, bool) {
	if h == nil || !h.bundleEnabled {
		return BundleEntitlement{}, false
	}
	if h.bundleResolver != nil {
		if ent, ok := h.bundleResolver(r, rc); ok {
			if ent.ClientIP == "" && r != nil {
				ent.ClientIP = middleware.ClientIP(r)
			}
			// NEVER read untrusted X-Omega-Surface here; derive default strictly from auth method.
			if strings.TrimSpace(ent.Surface) == "" {
				switch {
				case ent.HasVerifiedFE1Envelope && r != nil:
					ent.Surface, _ = resolveDelegatedSurfaceAndFlex(r.Context(), r)
				case ent.AuthMethod == "tui_jwt":
					ent.Surface = redisstate.SurfaceOmegaTUI
				default:
					ent.Surface = redisstate.SurfaceAPI
				}
			}
			ent.Surface = redisstate.NormalizeBundleSurface(ent.Surface)
			// Enforce per-seat keying when Subject wasn't explicitly set by a trusted resolver.
			if strings.TrimSpace(ent.Subject) == "" {
				if subj, err := bundleSeatSubject(ent.OrgID, ent.UserID); err == nil {
					ent.Subject = subj
				} else {
					ent.SeatMissing = true
				}
			}
			return ent, true
		}
	}
	if h.keyStore == nil {
		return BundleEntitlement{}, false
	}

	var apiKey *authpkg.APIKey
	hasFE1 := false
	if r != nil {
		if del := authpkg.DelegatedPrincipal(r.Context()); del != nil {
			apiKey = del
			hasFE1 = true
		}
	}
	if apiKey == nil && rc != nil {
		apiKey = h.lookupRequestKey(rc)
	}
	if apiKey == nil {
		return BundleEntitlement{}, false
	}

	md := h.keyStore.MetadataOf(apiKey)
	if md == nil {
		md = apiKey.Metadata
	}

	// For verified fe1 Console/Eval envelopes, the synthetic delegated principal
	// carries org_id + user_id; look up the seat's synced bundle entitlement in
	// KeyStore so Console and Eval runs enter bundle admission cleanly.
	if hasFE1 && strings.TrimSpace(md[metaBundleTier]) == "" {
		orgID := strings.TrimSpace(md["org_id"])
		userID := strings.TrimSpace(md["user_id"])
		if seatMD := h.keyStore.BundleSeatMetadata(orgID, userID); len(seatMD) > 0 {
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

	return resolveBundleEntitlementFromMetadata(r, md, hasFE1)
}

// verifyTUIJWT validates an HS256-signed TUI session JWT issued by the control plane and
// returns its trusted per-seat BundleEntitlement. Returns (zero, false) when the
// bearer token is not a valid TUI JWT signed by secret or is missing the
// mandatory non-empty "fam" (token family ID) claim.
func verifyTUIJWT(r *http.Request, secret string, now time.Time) (BundleEntitlement, bool) {
	ent, ok, _ := verifyTUIJWTWithReason(r, secret, now)
	return ent, ok
}

// verifyTUIJWTWithReason validates an HS256-signed TUI session JWT. If the token
// carries a valid signature for secret (confirming it is a TUI JWT) but lacks a
// valid non-empty "fam" claim, it returns (zero, false, 401 tui_session_invalid)
// so middleware rejects it immediately instead of falling through.
func verifyTUIJWTWithReason(r *http.Request, secret string, now time.Time) (BundleEntitlement, bool, *models.APIError) {
	if r == nil || len(secret) < 16 {
		return BundleEntitlement{}, false, nil
	}
	authz := strings.TrimSpace(r.Header.Get("Authorization"))
	if !strings.HasPrefix(authz, "Bearer ") {
		return BundleEntitlement{}, false, nil
	}
	token := strings.TrimSpace(strings.TrimPrefix(authz, "Bearer "))
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return BundleEntitlement{}, false, nil
	}
	signingInput := parts[0] + "." + parts[1]
	mac := hmac.New(sha256.New, []byte(secret))
	_, _ = mac.Write([]byte(signingInput))
	expectedSig := mac.Sum(nil)
	gotSig, err := base64.RawURLEncoding.DecodeString(parts[2])
	if err != nil || !hmac.Equal(gotSig, expectedSig) {
		return BundleEntitlement{}, false, nil
	}
	hdrBytes, err := base64.RawURLEncoding.DecodeString(parts[0])
	if err != nil {
		return BundleEntitlement{}, false, nil
	}
	var hdr struct {
		Alg string `json:"alg"`
	}
	if json.Unmarshal(hdrBytes, &hdr) != nil || hdr.Alg != "HS256" {
		return BundleEntitlement{}, false, nil
	}
	payloadBytes, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return BundleEntitlement{}, false, nil
	}
	var claims struct {
		Iss                  string   `json:"iss"`
		Sub                  string   `json:"sub"`
		OrgID                string   `json:"org_id"`
		UserID               string   `json:"user_id"`
		BundleTier           string   `json:"bundle_tier"`
		BundlePromo          bool     `json:"bundle_promo"`
		PromoExpiresAt       string   `json:"promo_expires_at"`
		BundlePromoExpiresAt string   `json:"bundle_promo_expires_at"`
		BillingMode          string   `json:"billing_mode"`
		AccountAgeDays       int      `json:"account_age_days"`
		AuthMethod           string   `json:"auth_method"`
		Fam                  string   `json:"fam"`
		Groups               []string `json:"groups"`
		Iat                  int64    `json:"iat"`
		Exp                  int64    `json:"exp"`
		Nbf                  int64    `json:"nbf"`
	}
	if json.Unmarshal(payloadBytes, &claims) != nil {
		return BundleEntitlement{}, false, nil
	}
	const maxTUIJWTLifetimeSec = int64((24*time.Hour + 5*time.Minute) / time.Second)
	nowUnix := now.UTC().Unix()
	if claims.Exp <= 0 || nowUnix >= claims.Exp {
		return BundleEntitlement{}, false, nil
	}
	if claims.Iat > 0 && claims.Exp-claims.Iat > maxTUIJWTLifetimeSec {
		return BundleEntitlement{}, false, nil
	}
	refUnix := max(nowUnix, time.Now().UTC().Unix())
	if claims.Exp-refUnix > maxTUIJWTLifetimeSec {
		return BundleEntitlement{}, false, nil
	}
	if claims.Nbf > 0 && nowUnix < claims.Nbf-5 {
		return BundleEntitlement{}, false, nil
	}
	if claims.Iat > 0 && claims.Iat > nowUnix+30 {
		return BundleEntitlement{}, false, nil
	}
	if wantIss := strings.TrimSpace(os.Getenv("AGENTCC_TUI_JWT_ISSUER")); wantIss != "" && strings.TrimSpace(claims.Iss) != wantIss {
		return BundleEntitlement{}, false, nil
	}
	if strings.TrimSpace(claims.BundleTier) == "" {
		return BundleEntitlement{}, false, nil
	}
	// Security P0: "fam" (token family ID) is MANDATORY on every HS256 TUI JWT so
	// no valid signed TUI JWT can ever bypass Redis family revocation.
	fam := strings.TrimSpace(claims.Fam)
	if fam == "" || fam != claims.Fam || len(fam) > 256 || strings.ContainsAny(fam, " \t\r\n{}") {
		return BundleEntitlement{}, false, tuiSessionInvalidError()
	}
	userID := strings.TrimSpace(claims.UserID)
	if userID == "" {
		userID = strings.TrimSpace(claims.Sub)
	}
	orgID := strings.TrimSpace(claims.OrgID)
	subject, seatErr := bundleSeatSubject(orgID, userID)
	var bm keyscope.BillingMode
	bmSet := false
	if strings.TrimSpace(claims.BillingMode) != "" {
		bm, bmSet = keyscope.ParseBillingMode(map[string]string{keyscope.MetaBillingMode: claims.BillingMode})
	}
	promoExp := strings.TrimSpace(claims.PromoExpiresAt)
	if promoExp == "" {
		promoExp = strings.TrimSpace(claims.BundlePromoExpiresAt)
	}
	return BundleEntitlement{
		Subject:        subject,
		OrgID:          orgID,
		UserID:         userID,
		SeatMissing:    seatErr != nil,
		Tier:           catalog.BundleTier(strings.TrimSpace(claims.BundleTier)),
		IsPromo:        claims.BundlePromo,
		PromoExpiresAt: promoExp,
		AuthMethod:     "tui_jwt",
		Surface:        redisstate.SurfaceOmegaTUI,
		TokenFamilyID:  fam,
		TokenExpiresAt: time.Unix(claims.Exp, 0).UTC(),
		ClientIP:       middleware.ClientIP(r),
		BillingMode:    bm,
		BillingModeSet: bmSet,
		AccountAgeDays: claims.AccountAgeDays,
		Interactive:    true,
		Groups:         sanitizeTUIGroups(claims.Groups),
	}, true, nil
}

// admitBundleNonChatEndpoint rejects excluded endpoints (audio, video, image,
// realtime, /v1/completions, /v1/embeddings, /v1/rerank, /v1beta/*,
// /v1/messages/count_tokens) whenever the caller is operating under bundle funding.
// Note: /v1/messages and /v1/responses are ADMITTED via admitBundleAnthropicRequest
// and admitBundleResponsesRequest!
func (h *Handlers) admitBundleNonChatEndpoint(r *http.Request, rc *models.RequestContext, endpointType string) *models.APIError {
	ent, ok := h.resolveBundleEntitlement(r, rc)
	if !ok {
		return nil
	}
	if strings.EqualFold(strings.TrimSpace(string(ent.Tier)), "inactive") {
		return &models.APIError{
			Status:  http.StatusForbidden,
			Type:    models.ErrTypePermission,
			Code:    "bundle_seat_inactive",
			Message: "Model bundle seat is inactive or revoked",
		}
	}
	// Keys opted into bundle_then_wallet fall through cleanly to normal
	// wallet/BYOK routing on non-bundle endpoints; bundle_only hard-blocks.
	if ent.BillingModeSet && ent.BillingMode.AllowsWalletFallback() {
		return nil
	}
	path := ""
	if r != nil && r.URL != nil {
		path = r.URL.Path
	}
	if err := catalog.CheckBundleEndpointAllowed(path, endpointType); err != nil {
		return &models.APIError{
			Status:  http.StatusForbidden,
			Type:    models.ErrTypePermission,
			Code:    "bundle_endpoint_excluded",
			Message: fmt.Sprintf("Endpoint %q is excluded from %s bundle funding", endpointType, ent.Tier),
		}
	}
	return nil
}

// bundleOSSTargetsKey stores the ordered OSS routing targets selected by
// OSSRoutingController on the request context so dispatch & failover strictly
// follow the active serverless/hybrid mode.
type bundleOSSTargetsKey struct{}

func withBundleOSSTargets(ctx context.Context, targets []routing.OSSTarget) context.Context {
	if len(targets) == 0 {
		return ctx
	}
	cp := append([]routing.OSSTarget(nil), targets...)
	return context.WithValue(ctx, bundleOSSTargetsKey{}, cp)
}

func bundleOSSTargetsFromContext(ctx context.Context) []routing.OSSTarget {
	if ctx == nil {
		return nil
	}
	targets, _ := ctx.Value(bundleOSSTargetsKey{}).([]routing.OSSTarget)
	return targets
}

// resolveBundleOSSProvider selects the primary provider strictly from the
// ordered targets produced by OSSRoutingController.SelectTargets, refusing
// fail-closed (503) if no registered ZDR OSS provider can serve.
func (h *Handlers) resolveBundleOSSProvider(rc *models.RequestContext, targets []routing.OSSTarget) (providers.Provider, error) {
	if h == nil || h.registry == nil || len(targets) == 0 {
		return nil, ossPoolUnavailableError(nil)
	}
	for _, t := range targets {
		effectiveModel := rc.Model
		if t.ModelOverride != "" {
			effectiveModel = t.ModelOverride
		}
		if err := h.enforceOSSFailoverIsolation(rc, t.ProviderID, effectiveModel); err != nil {
			continue
		}
		p, ok := h.registry.GetProvider(t.ProviderID)
		if !ok || p == nil {
			continue
		}
		rc.Provider = t.ProviderID
		if t.ModelOverride != "" && rc.Request != nil {
			rc.Request.Model = t.ModelOverride
		}
		return p, nil
	}
	return nil, ossPoolUnavailableError(fmt.Errorf("no registered OSS ZDR provider available for model %q", rc.Model))
}

// ensureStatusCode returns codes with want appended if not already present.
func ensureStatusCode(codes []int, want int) []int {
	for _, c := range codes {
		if c == want {
			return codes
		}
	}
	out := make([]int, len(codes)+1)
	copy(out, codes)
	out[len(codes)] = want
	return out
}

// bundleOSSFailover builds an ordered request-scoped Failover over ONLY the
// admitted OSS targets (dedicated SGLang -> ZDR serverless spillover/failover)
// including HTTP 404 in failover status codes so model-ID drift fails over cleanly.
func (h *Handlers) bundleOSSFailover(rc *models.RequestContext, targets []routing.OSSTarget, effective *routing.Failover) *routing.Failover {
	if h == nil || h.registry == nil || len(targets) == 0 {
		return nil
	}
	var rTargets []routing.RoutingTarget
	for i, t := range targets {
		effectiveModel := rc.Model
		if t.ModelOverride != "" {
			effectiveModel = t.ModelOverride
		}
		if h.enforceOSSFailoverIsolation(rc, t.ProviderID, effectiveModel) != nil {
			continue
		}
		if _, ok := h.registry.GetProvider(t.ProviderID); !ok {
			continue
		}
		rTargets = append(rTargets, routing.RoutingTarget{
			ProviderID:    t.ProviderID,
			Priority:      i + 1,
			Weight:        100,
			ModelOverride: t.ModelOverride,
			Healthy:       true,
		})
	}
	if len(rTargets) == 0 {
		return nil
	}
	cfg := config.FailoverConfig{
		Enabled:       true,
		MaxAttempts:   len(rTargets),
		OnStatusCodes: append([]int(nil), routing.OSSFailoverStatusCodes...),
		OnTimeout:     true,
	}
	var retryer *routing.Retryer
	var cbReg *routing.CircuitBreakerRegistry
	if effective != nil {
		baseCfg, baseRetryer := effective.Settings()
		if len(baseCfg.OnStatusCodes) > 0 {
			cfg.OnStatusCodes = ensureStatusCode(append([]int(nil), baseCfg.OnStatusCodes...), http.StatusNotFound)
		}
		cfg.PerAttemptTimeout = baseCfg.PerAttemptTimeout
		retryer = baseRetryer
		cbReg = effective.Breakers()
	}
	tr := routing.NewTargetRouter(map[string][]routing.RoutingTarget{rc.Model: rTargets}, &routing.OrderedStrategy{}, nil)
	return routing.NewFailover(cfg, tr, retryer, cbReg)
}

func sanitizeTUIGroups(raw []string) []string {
	if len(raw) == 0 {
		return nil
	}
	out := make([]string, 0, len(raw))
	for _, g := range raw {
		g = strings.TrimSpace(g)
		if g == "" || len(g) > 128 || strings.ContainsAny(g, ", \t\r\n{}") {
			continue
		}
		out = append(out, g)
	}
	return out
}

func isNonV1BundleGuardedPath(p string) bool {
	if p == "/a2a" || strings.HasPrefix(p, "/a2a/") ||
		p == "/mcp" || strings.HasPrefix(p, "/mcp/") ||
		p == "/agentcc/account-pools" || strings.HasPrefix(p, "/agentcc/account-pools/") {
		return true
	}
	for _, root := range middleware.SpeechRelayRoots() {
		if root != "" && (p == root || strings.HasPrefix(p, root+"/")) {
			return true
		}
	}
	return false
}

// bundleEndpointGuard sits inside KeyAuth and outside route dispatch so EVERY
// non-admitted inference endpoint under /v1/* or /v1beta/* fails closed with
// 403 bundle_endpoint_excluded for bundle-funded callers (and non-/v1 wallet
// surfaces like /a2a, /mcp, /agentcc/account-pools, and speech relays are
// blocked for bundle_only keys), while admitting /v1/chat/completions,
// /v1/messages (Claude Code), and /v1/responses (Codex CLI).
func bundleEndpointGuard(h *Handlers, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if h == nil || !h.bundleEnabled || r == nil || r.URL == nil {
			next.ServeHTTP(w, r)
			return
		}
		p := r.URL.Path
		isV1 := strings.HasPrefix(p, "/v1/") || strings.HasPrefix(p, "/v1beta/")
		isNonV1 := !isV1 && isNonV1BundleGuardedPath(p)
		if !isV1 && !isNonV1 {
			next.ServeHTTP(w, r)
			return
		}
		if isV1 && (middleware.IsPublicDeviceAuthPath(p) || (capPublicDiscovery(r.Method, p) && r.URL.RawPath == "")) {
			next.ServeHTTP(w, r)
			return
		}
		if isV1 && r.Method == http.MethodPost && r.URL.RawPath == "" {
			switch p {
			case "/v1/chat/completions", "/v1/messages", "/v1/responses":
				next.ServeHTTP(w, r)
				return
			}
		}
		rc := models.AcquireRequestContext()
		setAuthMetadataFromRequest(rc, r)
		var apiErr *models.APIError
		if tuiKey := authpkg.BundleTUIPrincipal(r.Context()); tuiKey != nil && isTUIJWTMCPOrToolsPath(nil, p) {
			// Verified Omega TUI / CLI login sessions are admitted on MCP, /v1/tools/*,
			// and /v1/connectors/{serverId}/proxy unless their seat is inactive or their
			// token family, seat (org:user), or org has been revoked. Static bundle_only
			// API keys remain excluded below.
			if ent, ok := h.resolveBundleEntitlement(r, rc); ok {
				if strings.EqualFold(strings.TrimSpace(string(ent.Tier)), "inactive") {
					apiErr = &models.APIError{
						Status:  http.StatusForbidden,
						Type:    models.ErrTypePermission,
						Code:    "bundle_seat_inactive",
						Message: "Model bundle seat is inactive or revoked",
					}
				} else if revErr := checkTUISeatAndOrgRevocation(r.Context(), h.bundleQuota, h.bundleEnabled, ent); revErr != nil {
					apiErr = revErr
				}
			} else if md := tuiKey.Metadata; len(md) > 0 {
				orgID := strings.TrimSpace(md["org_id"])
				userID := strings.TrimSpace(md["user_id"])
				subject, seatErr := bundleSeatSubject(orgID, userID)
				fallbackEnt := BundleEntitlement{
					OrgID:         orgID,
					UserID:        userID,
					Subject:       subject,
					SeatMissing:   seatErr != nil,
					TokenFamilyID: strings.TrimSpace(md[metaBundleTokenFamily]),
				}
				if revErr := checkTUISeatAndOrgRevocation(r.Context(), h.bundleQuota, h.bundleEnabled, fallbackEnt); revErr != nil {
					apiErr = revErr
				}
			}
		} else if isNonV1 {
			if ent, ok := h.resolveBundleEntitlement(r, rc); ok {
				if strings.EqualFold(strings.TrimSpace(string(ent.Tier)), "inactive") {
					apiErr = &models.APIError{
						Status:  http.StatusForbidden,
						Type:    models.ErrTypePermission,
						Code:    "bundle_seat_inactive",
						Message: "Model bundle seat is inactive or revoked",
					}
				} else if !ent.BillingModeSet || !ent.BillingMode.AllowsWalletFallback() {
					apiErr = &models.APIError{
						Status:  http.StatusForbidden,
						Type:    models.ErrTypePermission,
						Code:    "bundle_endpoint_excluded",
						Message: fmt.Sprintf("Endpoint %q is excluded for bundle_only key on %s tier", p, ent.Tier),
					}
				}
			}
		} else {
			apiErr = h.admitBundleNonChatEndpoint(r, rc, "")
		}
		rc.Release()
		if apiErr != nil {
			writeBundleEndpointRefusal(w, r, apiErr)
			return
		}
		next.ServeHTTP(w, r)
	})
}

func writeBundleEndpointRefusal(w http.ResponseWriter, r *http.Request, apiErr *models.APIError) {
	if r != nil && r.URL != nil {
		if strings.HasPrefix(r.URL.Path, "/v1/messages") {
			writeAnthropicErrorFromError(w, apiErr)
			return
		}
		if strings.HasPrefix(r.URL.Path, "/v1beta/") {
			genaifmt.WriteError(w, apiErr.Status, "PERMISSION_DENIED", apiErr.Message)
			return
		}
	}
	models.WriteError(w, apiErr)
}

// estimateBundleInputTokens conservatively estimates prompt tokens including
// messages PLUS tool/function definitions and structured response schemas so
// large agent tool catalogs cannot bypass the 128K context cap or under-reserve holds.
func estimateBundleInputTokens(req *models.ChatCompletionRequest) int {
	if req == nil {
		return 0
	}
	total := tokenizer.EstimateTokens(req.Messages)
	if len(req.Tools) > 0 {
		if raw, err := json.Marshal(req.Tools); err == nil && len(raw) > 0 {
			total += (len(raw)+2)/3 + 16*len(req.Tools)
		}
	}
	if req.ResponseFormat != nil {
		if raw, err := json.Marshal(req.ResponseFormat); err == nil && len(raw) > 0 {
			total += (len(raw) + 2) / 3
		}
	}
	if req.Extra != nil {
		for _, field := range []string{"functions", "function_call", "tool_choice"} {
			if raw, ok := req.Extra[field]; ok && len(raw) > 0 {
				total += (len(raw) + 2) / 3
			}
		}
	}
	return total
}

// estimateRawBodyInputTokens conservatively estimates input tokens for native
// /v1/messages and /v1/responses payloads (text, messages/input, system, tools).
func estimateRawBodyInputTokens(body []byte, media tokenizer.MultimodalSummary) int {
	textBytes := len(body) - media.TotalMediaBytes
	if textBytes < 0 {
		textBytes = 0
	}
	est := (textBytes+2)/3 + 32
	if media.HasMultimodal() {
		est += tokenizer.ConservativeMediaHoldTokens(media)
	}
	return est
}

// forceBundleZDRLogging enforces ZDR content-free logging on every admitted
// bundle request so gateway logs, webhook flusher, and OTel spans NEVER retain
// prompt or completion bodies.
func forceBundleZDRLogging(rc *models.RequestContext) {
	if rc == nil {
		return
	}
	rc.Privacy.ContentMode = models.ContentModeNone
	rc.Privacy.Source = "bundle_zdr"
	rc.Privacy.GatewayLogStorageMode = models.LogStorageModeOff
	rc.SetMetadata(metaBundleZDR, "true")
	rc.SetMetadata("gateway_log_storage_mode", models.LogStorageModeOff)
}

// bundleAdmissionInput abstracts the small endpoint-specific differences between
// /v1/chat/completions, /v1/messages, and /v1/responses so all three harnesses
// execute the EXACT same policy, multimodal, quota, ZDR, header, and settlement engine.
type bundleAdmissionInput struct {
	endpointType string
	chatReq      *models.ChatCompletionRequest // non-nil for /v1/chat/completions
	rawBody      []byte                        // non-nil for /v1/messages & /v1/responses
	maxOutField  string                        // "max_tokens" or "max_output_tokens"
	reqMaxOut    int
	media        tokenizer.MultimodalSummary
	estInput     int
}

func rewriteRawJSONIntField(body []byte, field string, val int) []byte {
	var m map[string]json.RawMessage
	if err := json.Unmarshal(body, &m); err != nil || m == nil {
		return body
	}
	m[field] = json.RawMessage(strconv.Itoa(val))
	out, err := json.Marshal(m)
	if err != nil {
		return body
	}
	return out
}

func (h *Handlers) admitBundleInference(ctx context.Context, r *http.Request, rc *models.RequestContext, in *bundleAdmissionInput) ([]byte, []routing.OSSTarget, *models.APIError) {
	ent, ok := h.resolveBundleEntitlement(r, rc)
	if !ok {
		return in.rawBody, nil, nil
	}

	path := ""
	if r != nil && r.URL != nil {
		path = r.URL.Path
	}
	if err := catalog.CheckBundleEndpointAllowed(path, in.endpointType); err != nil {
		return in.rawBody, nil, &models.APIError{
			Status:  http.StatusForbidden,
			Type:    models.ErrTypePermission,
			Code:    "bundle_endpoint_excluded",
			Message: err.Error(),
		}
	}

	// Defense-in-depth: immediately reject revoked TUI token families ("fam")
	// even if a handler is invoked directly without tuiJWTAuthMiddleware.
	if ent.TokenFamilyID != "" {
		if h.bundleQuota == nil {
			return in.rawBody, nil, bundleQuotaUnavailableError()
		}
		revoked, err := h.bundleQuota.IsTUIFamilyRevoked(ctx, ent.TokenFamilyID)
		if err != nil {
			return in.rawBody, nil, bundleQuotaUnavailableError()
		}
		if revoked {
			return in.rawBody, nil, tuiSessionRevokedError()
		}
	}

	// Fail closed immediately for inactive or newly opted-in unsynced seats
	// before seat attribution / policy checks.
	if strings.EqualFold(strings.TrimSpace(string(ent.Tier)), "inactive") {
		return in.rawBody, nil, &models.APIError{
			Status:  http.StatusForbidden,
			Type:    models.ErrTypePermission,
			Code:    "bundle_seat_inactive",
			Message: "Model bundle seat is inactive or revoked",
		}
	}

	// Enforce strict per-seat keying (org_id:user_id). Fail closed if user_id is missing.
	if ent.SeatMissing || strings.TrimSpace(ent.Subject) == "" {
		return in.rawBody, nil, &models.APIError{
			Status:  http.StatusForbidden,
			Type:    models.ErrTypePermission,
			Code:    "bundle_seat_required",
			Message: catalog.ErrBundleSeatRequired.Error(),
		}
	}

	// 0. Resolve operator-configured tier policy (fails closed if unconfigured).
	if h.bundlePolicies == nil {
		return in.rawBody, nil, &models.APIError{
			Status:  http.StatusServiceUnavailable,
			Type:    models.ErrTypeServer,
			Code:    "bundle_tier_unconfigured",
			Message: "Bundle tier policy catalog is not configured",
		}
	}
	pol, err := h.bundlePolicies.Policy(ent.Tier, ent.IsPromo, ent.AccountAgeDays)
	if err != nil {
		return in.rawBody, nil, &models.APIError{
			Status:  http.StatusForbidden,
			Type:    models.ErrTypePermission,
			Code:    "unknown_bundle_tier",
			Message: err.Error(),
		}
	}

	// 1. Surface, static key, billing_mode, and datacenter IP gate.
	allowWallet := ent.BillingModeSet && ent.BillingMode.AllowsWalletFallback()
	surface := redisstate.NormalizeBundleSurface(ent.Surface)
	caller := catalog.BundleCallerAuth{
		Tier:                   ent.Tier,
		IsPromo:                ent.IsPromo,
		AuthMethod:             ent.AuthMethod,
		Surface:                surface,
		ClientIP:               ent.ClientIP,
		ClientASN:              ent.ClientASN,
		HasVerifiedFE1Envelope: ent.HasVerifiedFE1Envelope,
		BillingMode:            ent.BillingMode,
		BillingModeSet:         ent.BillingModeSet,
		AccountAgeDays:         ent.AccountAgeDays,
		EvalFlex:               ent.EvalFlex,
		Interactive:            ent.Interactive,
	}
	if err := pol.CheckSurfaceAndKey(caller, h.dcIPGate); err != nil {
		// N7: Never brick a customer's existing static API key when billing_mode
		// permits wallet/BYOK fallback (bundle_then_wallet): fall through cleanly
		// to normal managed-wallet/BYOK routing while keeping strict 403 on
		// bundle_only (and unset default bundle_only) static keys.
		if errors.Is(err, catalog.ErrStaticKeyBlockedOnFreeTier) && allowWallet {
			return in.rawBody, nil, nil
		}
		code := "bundle_access_denied"
		switch {
		case errors.Is(err, catalog.ErrStaticKeyBlockedOnFreeTier):
			code = "static_key_not_allowed_on_promo"
		case errors.Is(err, catalog.ErrDatacenterIPBlocked):
			code = "datacenter_ip_blocked"
		case errors.Is(err, catalog.ErrInvalidBillingMode):
			code = "invalid_billing_mode"
		}
		return in.rawBody, nil, &models.APIError{
			Status:  http.StatusForbidden,
			Type:    models.ErrTypePermission,
			Code:    code,
			Message: err.Error(),
		}
	}

	// 2. Pool-scoped auto resolution or canonical bundle model classification.
	// When billing_mode == bundle_then_wallet, non-bundle or out-of-tier models
	// (including org BYOK models) pass cleanly through to normal wallet/BYOK routing!
	var spec catalog.BundleModelSpec
	if catalog.IsBundleAutoModel(rc.Model) {
		pref := ""
		if r != nil {
			pref = r.Header.Get(autoPreferenceHeader)
		}
		complexity := 15
		if in.chatReq != nil {
			complexity = routing.ScoreComplexity(in.chatReq)
		}
		resolved, err := pol.ResolveAutoModel(pref, complexity)
		if err != nil {
			return in.rawBody, nil, &models.APIError{
				Status:  http.StatusForbidden,
				Type:    models.ErrTypePermission,
				Code:    "bundle_auto_denied",
				Message: err.Error(),
			}
		}
		spec = h.bundlePolicies.ApplyRateOverrides(resolved)
		rc.SetMetadata("auto_requested", rc.Model)
		rc.Model = spec.CanonicalID
		if in.chatReq != nil {
			in.chatReq.Model = spec.CanonicalID
		} else if len(in.rawBody) > 0 {
			if rewritten, rwErr := rewriteRequestModel(in.rawBody, spec.CanonicalID); rwErr == nil {
				in.rawBody = rewritten
			}
		}
	} else {
		var known bool
		spec, known = catalog.ClassifyBundleModel(rc.Model)
		if !known || spec.Class == catalog.BundleClassExcluded {
			if allowWallet {
				// Non-bundle/BYOK model under bundle_then_wallet: bypass bundle
				// admission cleanly so normal BYOK or managed-credit wallet handles it.
				return in.rawBody, nil, nil
			}
			return in.rawBody, nil, &models.APIError{
				Status:  http.StatusForbidden,
				Type:    models.ErrTypePermission,
				Code:    "bundle_model_excluded",
				Message: fmt.Sprintf("Model %q is excluded from bundle funding", rc.Model),
			}
		}
		if !pol.AllowsModel(spec) {
			if allowWallet {
				// Out-of-tier model under bundle_then_wallet: bypass bundle
				// admission cleanly so normal BYOK or managed-credit wallet handles it.
				return in.rawBody, nil, nil
			}
			return in.rawBody, nil, &models.APIError{
				Status:  http.StatusForbidden,
				Type:    models.ErrTypePermission,
				Code:    "bundle_model_not_in_tier",
				Message: fmt.Sprintf("Model %q (%s) is not available on bundle tier %q", spec.CanonicalID, spec.Class, ent.Tier),
			}
		}
		spec = h.bundlePolicies.ApplyRateOverrides(spec)
		rc.Model = spec.CanonicalID
		if in.chatReq != nil {
			in.chatReq.Model = spec.CanonicalID
		} else if len(in.rawBody) > 0 {
			if rewritten, rwErr := rewriteRequestModel(in.rawBody, spec.CanonicalID); rwErr == nil {
				in.rawBody = rewritten
			}
		}
	}

	// Refuse x-agentcc-async on bundle-funded requests: async queues return 202
	// immediately and run the request finalizer before the job executes, which
	// would release concurrency leases & dedicated slots early.
	if r != nil && strings.EqualFold(strings.TrimSpace(r.Header.Get("x-agentcc-async")), "true") {
		return in.rawBody, nil, &models.APIError{
			Status:  http.StatusBadRequest,
			Type:    models.ErrTypeInvalidRequest,
			Code:    "bundle_async_not_supported",
			Message: "Asynchronous execution (x-agentcc-async) is not supported on model-bundle funded requests",
		}
	}

	// Record trusted bundle metadata and force ZDR content-free logging on EVERY
	// admitted bundle request so gateway logs NEVER retain prompt/completion bodies.
	rc.SetMetadata(metaBundleTier, string(ent.Tier))
	rc.SetMetadata(metaBundleSurface, surface)
	if ent.IsPromo {
		rc.SetMetadata(metaBundlePromo, "true")
	}
	if ent.BillingModeSet {
		rc.SetMetadata(metaBundleBillingMode, ent.BillingMode.String())
	} else {
		rc.SetMetadata(metaBundleBillingMode, keyscope.BillingModeBundleOnly)
	}
	forceBundleZDRLogging(rc)

	// 2b. Native /v1/responses and /v1/messages strict top-level key, beta,
	// and tool allowlists (runs only once bundle funding is confirmed, before
	// any quota hold; keeps lossless native Anthropic pass-through intact).
	if in.endpointType == "responses" {
		if pErr := validateBundleResponsesParams(in.rawBody); pErr != nil {
			return in.rawBody, nil, pErr
		}
	} else if in.endpointType == "anthropic_messages" {
		betaHeader := ""
		if r != nil {
			betaHeader = strings.Join(r.Header.Values("anthropic-beta"), ",")
		}
		if pErr := validateBundleAnthropicParams(in.rawBody, betaHeader); pErr != nil {
			return in.rawBody, nil, pErr
		}
	}

	// 3. Multimodal gating: reject unbounded multimodal parts (image_url,
	// input_audio, file/PDF, document) on free_taste & promo tiers, and enforce
	// bounded media limits + conservative media hold on paid tiers.
	if in.media.HasMultimodal() {
		if pol.IsTasteTier || pol.IsPromo {
			return in.rawBody, nil, &models.APIError{
				Status:  http.StatusBadRequest,
				Type:    models.ErrTypeInvalidRequest,
				Code:    "bundle_multimodal_not_allowed",
				Message: fmt.Sprintf("Multimodal parts (%s) are not allowed on %s (promo=%v) bundle tier", strings.Join(in.media.PartTypes, ", "), pol.Tier, pol.IsPromo),
			}
		}
		if in.media.TotalParts > catalog.BundlePaidMaxMediaParts || in.media.TotalMediaBytes > catalog.BundlePaidMaxMediaBytes {
			return in.rawBody, nil, &models.APIError{
				Status:  http.StatusBadRequest,
				Type:    models.ErrTypeInvalidRequest,
				Code:    "bundle_multimodal_limit_exceeded",
				Message: fmt.Sprintf("Multimodal payload exceeds paid bundle bounds (parts=%d/%d, bytes=%d/%d)", in.media.TotalParts, catalog.BundlePaidMaxMediaParts, in.media.TotalMediaBytes, catalog.BundlePaidMaxMediaBytes),
			}
		}
	}

	// 4. Payload clamps (n=1, max_tokens <= MaxOutputTokens, context <= MaxContextTokens).
	var effectiveMaxTokens int
	var effectiveN int = 1
	estInput := in.estInput
	// estimateRawBodyInputTokens already includes ConservativeMediaHoldTokens for
	// native /v1/messages and /v1/responses (in.chatReq == nil); only add it here
	// for chat completions so native media holds are never double-counted.
	if in.chatReq != nil && in.media.HasMultimodal() {
		estInput += tokenizer.ConservativeMediaHoldTokens(in.media)
	}
	if in.chatReq != nil {
		clamped, err := pol.ClampChatRequest(false, in.chatReq, estInput)
		if err != nil {
			code := "bundle_payload_rejected"
			if errors.Is(err, catalog.ErrBundleContextExceeded) {
				code = "bundle_context_exceeded"
			}
			return in.rawBody, nil, &models.APIError{
				Status:  http.StatusBadRequest,
				Type:    models.ErrTypeInvalidRequest,
				Code:    code,
				Message: err.Error(),
			}
		}
		effectiveMaxTokens = clamped.MaxTokens
		effectiveN = clamped.N
	} else {
		if pol.MaxContextTokens > 0 && estInput > pol.MaxContextTokens {
			return in.rawBody, nil, &models.APIError{
				Status:  http.StatusBadRequest,
				Type:    models.ErrTypeInvalidRequest,
				Code:    "bundle_context_exceeded",
				Message: fmt.Sprintf("%s: estimated %d tokens > %d limit", catalog.ErrBundleContextExceeded.Error(), estInput, pol.MaxContextTokens),
			}
		}
		outCap := pol.MaxOutputTokens
		if outCap <= 0 {
			outCap = catalog.BundleMaxOutputTokens
		}
		effectiveMaxTokens = in.reqMaxOut
		if effectiveMaxTokens <= 0 || effectiveMaxTokens > outCap {
			effectiveMaxTokens = outCap
			if in.maxOutField != "" && len(in.rawBody) > 0 {
				in.rawBody = rewriteRawJSONIntField(in.rawBody, in.maxOutField, outCap)
			}
		}
	}

	// Conservative upper bound: +25% + 64 tokens safety margin over heuristic.
	upperInput := estInput + estInput/4 + 64

	// 5. Mandatory fail-closed durable Redis quota store.
	if h.bundleQuota == nil {
		return in.rawBody, nil, bundleQuotaUnavailableError()
	}

	now := h.bundleQuota.ServerTime(ctx)
	offPeak := h.ossRouting != nil && h.ossRouting.IsOffPeak(now)
	if offPeak {
		rc.SetMetadata(metaBundleOffPeak, "true")
	}
	if ent.EvalFlex {
		rc.SetMetadata(metaBundleEvalFlex, "true")
	}

	holdEst, err := catalog.EstimateBundleHold(spec, routerbilling.Caps{
		InputTokens: upperInput,
		MaxTokens:   effectiveMaxTokens,
		N:           effectiveN,
	}, offPeak, ent.EvalFlex)
	if err != nil {
		return in.rawBody, nil, &models.APIError{
			Status:  http.StatusBadRequest,
			Type:    models.ErrTypeInvalidRequest,
			Code:    "bundle_hold_invalid",
			Message: err.Error(),
		}
	}

	// Parse promo_expires_at (prefer per-seat metadata, else gateway config).
	// Promotional grants MUST have an explicit expiration timestamp; unset fails closed.
	var promoExpiresAtUnix int64
	if pol.IsPromo && !pol.IsTasteTier {
		rawExp := strings.TrimSpace(ent.PromoExpiresAt)
		if rawExp == "" {
			rawExp = strings.TrimSpace(h.bundlePromoExpiresAt)
		}
		if rawExp == "" {
			return in.rawBody, nil, &models.APIError{
				Status:  http.StatusForbidden,
				Type:    models.ErrTypePermission,
				Code:    "promo_expired",
				Message: "Promotional bundle grant requires an explicit expiration timestamp",
			}
		}
		parsedExp, pErr := time.Parse(time.RFC3339, rawExp)
		if pErr != nil {
			return in.rawBody, nil, &models.APIError{
				Status:  http.StatusForbidden,
				Type:    models.ErrTypePermission,
				Code:    "promo_expired",
				Message: "Invalid promotional expiration timestamp",
			}
		}
		promoExpiresAtUnix = parsedExp.UTC().Unix()
	}

	nonce := newBundleNonce(rc.RequestID)
	tranches := h.bundlePolicies.PromoTranches()
	var seatExpTime time.Time
	if pol.IsPromo && !pol.IsTasteTier && promoExpiresAtUnix > 0 {
		seatExpTime = time.Unix(promoExpiresAtUnix, 0).UTC()
	}
	periodKey := catalog.BundlePeriodKeyForSchedule(now, pol.IsPromo, tranches)
	weekKey, weekResetsAt := catalog.BundleWeekWindowForScheduleWithExpiry(now, pol.IsPromo, tranches, seatExpTime)
	dayKey := now.Format("2006-01-02")

	allowSlowLane := ent.Interactive && catalog.IsOSSBundleClass(spec.Class) && pol.AllowSlowLane && !pol.IsTasteTier && !pol.IsPromo
	orgID := ent.OrgID
	if orgID == "" {
		orgID = rc.Metadata["org_id"]
	}

	holdTTL := h.bundleHoldTTL()
	reserveReq := redisstate.BundleReserveRequest{
		Subject:                 ent.Subject,
		OrgID:                   orgID,
		Nonce:                   nonce,
		Model:                   spec.CanonicalID,
		Surface:                 surface,
		PeriodKey:               periodKey,
		WeekKey:                 weekKey,
		DayKey:                  dayKey,
		IsPromo:                 pol.IsPromo && !pol.IsTasteTier,
		PromoExpiresAtUnix:      promoExpiresAtUnix,
		IsTaste:                 pol.IsTasteTier,
		AllowWalletFallback:     allowWallet,
		WalletHold:              holdEst.WalletHoldMicros,
		WalletConcLimit:         pol.Concurrency,
		AllowSlowLaneFallback:   allowSlowLane,
		SlowLaneWeeklyCapMicros: pol.SlowLaneWeeklyCapMicros,
		SlowLaneWeeklyUncapped:  pol.SlowLaneWeeklyUncapped,
		HoldTTL:                 holdTTL,
		LeaseTTL:                holdTTL,
	}

	var modelAllowanceMicros int64
	if catalog.IsOSSBundleClass(spec.Class) {
		reserveReq.TryOSSBundle = true
		reserveReq.OSSBundleHold = holdEst.BundleHoldMicros
		reserveReq.CampaignHold = holdEst.CampaignHoldMicros
		reserveReq.OSSConcLimit = pol.Concurrency
		reserveReq.OSSWin5hReqLimit = pol.Window5hRequestLimit
		reserveReq.OSSDailyReqLimit = pol.DailyRequestLimit
		if !pol.IsTasteTier {
			modelAllowanceMicros = pol.MonthlyCapMicros(spec)
			if modelAllowanceMicros > 0 {
				poolUnits, uErr := catalog.USDToSharedPoolUnits(holdEst.BundleHoldMicros, modelAllowanceMicros)
				if uErr != nil {
					return in.rawBody, nil, &models.APIError{
						Status:  http.StatusBadRequest,
						Type:    models.ErrTypeInvalidRequest,
						Code:    "bundle_hold_invalid",
						Message: uErr.Error(),
					}
				}
				reserveReq.OSSPoolHoldUnits = poolUnits
				reserveReq.OSSPoolMonthlyCap = catalog.BundlePoolFullUnits
				reserveReq.OSSPoolWeeklyCap = pol.OSSWindowWeeklyCapUnits()
				reserveReq.OSSPoolWin5hCap = pol.OSSWindow5hCapUnits()
				reserveReq.OSSWin5hUncapped = pol.Window5hUncapped
				reserveReq.OSSWeeklyCOGSCap = pol.WeeklyCOGSCapMicros
				reserveReq.OSSWeeklyCOGSUncapped = pol.WeeklyCOGSUncapped
			}
			// If modelAllowanceMicros <= 0, OSSPoolMonthlyCap remains 0 -> Lua fails closed!
		}
		// On mixed tiers (OSS + Frontier), OSS models draw from shared OSS pool
		// FIRST and overflow into all_models_bundle SECOND.
		if pol.AllowsFrontier() {
			reserveReq.TryAllModelsBundle = true
			reserveReq.AllModelsHold = holdEst.WalletHoldMicros
			reserveReq.AllModelsConcLimit = pol.FrontierConcurrency
			reserveReq.AllModelsMonthlyCap = pol.FrontierPoolMonthlyMicros
			reserveReq.AllModelsWeeklyCap = (pol.FrontierPoolMonthlyMicros * pol.FrontierWindowWeeklyBps) / 10000
			if pol.FrontierWindow5hBps > 0 {
				reserveReq.AllModelsWin5hCap = (pol.FrontierPoolMonthlyMicros * pol.FrontierWindow5hBps) / 10000
			}
			reserveReq.AllModelsWin5hUncapped = pol.FrontierWindow5hUncapped
		}
	} else if spec.Class == catalog.BundleClassFrontier && pol.AllowsFrontier() {
		reserveReq.TryAllModelsBundle = true
		reserveReq.AllModelsHold = holdEst.BundleHoldMicros
		reserveReq.AllModelsConcLimit = pol.FrontierConcurrency
		reserveReq.AllModelsMonthlyCap = pol.FrontierPoolMonthlyMicros
		reserveReq.AllModelsWeeklyCap = pol.WindowWeeklyCapMicros(spec)
		reserveReq.AllModelsWin5hCap = pol.Window5hCapMicros(spec)
		reserveReq.AllModelsWin5hUncapped = pol.FrontierWindow5hUncapped
	}

	res, err := h.bundleQuota.Reserve(ctx, reserveReq)
	if err != nil {
		if errors.Is(err, redisstate.ErrBundleQuotaUnavailable) {
			return in.rawBody, nil, bundleQuotaUnavailableError()
		}
		return in.rawBody, nil, &models.APIError{
			Status:  http.StatusServiceUnavailable,
			Type:    models.ErrTypeServer,
			Code:    "bundle_quota_unavailable",
			Message: "Bundle quota store unavailable",
		}
	}
	if res.Status != redisstate.BundleStatusOK {
		// Under opt-in bundle_then_wallet, if bundle pool is exhausted and the
		// org holds real managed-credit funds in orgLedger (when bundle wallet
		// wasn't pre-seeded), allow seamless overflow to the org's managed wallet.
		if allowWallet && res.Status == redisstate.BundleStatusWalletExhausted &&
			h.orgLedger != nil && orgID != "" && h.orgLedger.BalanceMicros(orgID) > 0 {
			return in.rawBody, nil, nil
		}
		h.populateBundleHeaders(ctx, rc, ent.Subject, orgID, pol, spec, "", res.Status, now, periodKey, weekKey, weekResetsAt)
		return in.rawBody, nil, bundleReserveRefusalError(res)
	}

	// If slow-lane fallback activated, clamp output tokens <= 2048 and pin to Flash OSS.
	if res.SlowLane {
		if in.chatReq != nil {
			_, _ = pol.ClampChatRequest(true, in.chatReq, estInput)
		} else if len(in.rawBody) > 0 && in.maxOutField != "" {
			slowOut := pol.SlowFallbackMaxOutput
			if slowOut <= 0 {
				slowOut = catalog.BundleSlowFallbackMaxTokens
			}
			if in.reqMaxOut == 0 || in.reqMaxOut > slowOut {
				in.rawBody = rewriteRawJSONIntField(in.rawBody, in.maxOutField, slowOut)
			}
		}
		if !spec.SlowFallbackEligible {
			spec = h.bundlePolicies.ApplyRateOverrides(catalog.SlowFallbackModel())
			rc.Model = spec.CanonicalID
			if in.chatReq != nil {
				in.chatReq.Model = spec.CanonicalID
			} else if len(in.rawBody) > 0 {
				if rewritten, rwErr := rewriteRequestModel(in.rawBody, spec.CanonicalID); rwErr == nil {
					in.rawBody = rewritten
				}
			}
		}
		rc.SetMetadata(metaBundleSlowLane, "true")
	}

	rc.SetMetadata(metaBundleFundingSource, res.FundingSource)
	rc.SetMetadata(metaBundleNonce, nonce)
	rc.SetMetadata(metaBundleSubject, ent.Subject)
	rc.SetMetadata(metaBundleModel, spec.CanonicalID)
	rc.SetMetadata(metaBundleHoldUnits, strconv.FormatInt(res.HoldUnits, 10))
	rc.SetMetadata(metaBundleHoldMicros, strconv.FormatInt(res.HoldMicros, 10))
	rc.SetMetadata(metaBundleCampaignHold, strconv.FormatInt(res.CampaignHoldMicros, 10))
	// Pin bundle-funded requests to the admitted canonical model: clear caller
	// fallback lists so no downstream hop or routing rewrite can switch models
	// and ride the bundle at the admitted model's rate.
	rc.CallerFallbacks = nil
	if in.chatReq != nil && in.chatReq.Extra != nil {
		delete(in.chatReq.Extra, "models")
		delete(in.chatReq.Extra, "fallbacks")
	}

	// Select ordered ZDR OSS targets when funded by OSS lane.
	var selectedTargets []routing.OSSTarget
	var releaseDedicated func()
	if h.ossRouting != nil && routing.IsBundleOSSFunding(res.FundingSource) {
		targets, decision, selErr := h.ossRouting.SelectTargets(routing.OSSRouteRequest{
			Model:             spec.CanonicalID,
			FundingSource:     res.FundingSource,
			PreferredProvider: h.stickyPromptCacheProvider(rc, spec.CanonicalID),
			IsEvalFlex:        ent.EvalFlex,
			Now:               now,
		})
		if selErr != nil {
			h.cancelBundleHoldWithRetry(ent.Subject, nonce)
			return in.rawBody, nil, ossPoolUnavailableError(selErr)
		}
		rc.SetMetadata(metaBundleOSSRoutingMode, string(decision.Mode))
		if decision.Spillover {
			rc.SetMetadata(metaBundleOSSSpillover, "true")
		}

		allowFullCap := offPeak || ent.EvalFlex
		admitted := make([]routing.OSSTarget, 0, len(targets))
		for _, t := range targets {
			if t.Dedicated {
				if releaseDedicated != nil {
					continue
				}
				if rel, acquired := h.ossRouting.AcquireDedicatedSlotFor(spec.CanonicalID, t.ProviderID, allowFullCap); acquired {
					releaseDedicated = rel
					admitted = append(admitted, t)
				} else {
					rc.SetMetadata(metaBundleOSSSpillover, "true")
				}
				continue
			}
			admitted = append(admitted, t)
		}
		if len(admitted) == 0 {
			h.cancelBundleHoldWithRetry(ent.Subject, nonce)
			return in.rawBody, nil, ossPoolUnavailableError(fmt.Errorf("all dedicated and serverless ZDR OSS targets saturated for %q", spec.CanonicalID))
		}
		selectedTargets = admitted
	}

	// Populate initial live window headers (used immediately on streaming responses
	// and refreshed post-settlement on non-streaming responses).
	h.populateBundleHeaders(ctx, rc, ent.Subject, orgID, pol, spec, res.FundingSource, res.Status, now, periodKey, weekKey, weekResetsAt)

	// Register deterministic idempotent settlement with bounded retry outbox
	// (NEVER silently discard Complete/Cancel errors!).
	capturedSpec := spec
	capturedPol := pol
	capturedSubject := ent.Subject
	capturedOrgID := orgID
	capturedSurface := surface
	capturedNonce := nonce
	capturedFunding := res.FundingSource
	capturedOffPeak := offPeak
	capturedEvalFlex := ent.EvalFlex
	capturedAllowance := modelAllowanceMicros
	quotaStore := h.bundleQuota
	ossCtrl := h.ossRouting

	var settleOnce sync.Once
	settleFn := func() {
		settleOnce.Do(func() {
			if releaseDedicated != nil {
				releaseDedicated()
			}
			usage := extractBundleNormalizedUsage(rc)
			if !usage.HasUsage && len(rc.Errors) > 0 && !bundleDispatchedWithoutUsage(rc) {
				// Failed before upstream received the request: void full hold.
				h.cancelBundleHoldWithRetry(capturedSubject, capturedNonce)
				return
			}
			var actualPoolUnits, actualBundle, actualCampaign, actualWallet int64
			if !usage.HasUsage || bundleDispatchedWithoutUsage(rc) {
				// Upstream returned a successful response with omitted usage, or
				// was dispatched and ended without complete authoritative usage:
				// fail-safe settle conservative worst-case pre-flight hold.
				actualPoolUnits = res.HoldUnits
				actualBundle = res.HoldMicros
				actualCampaign = res.CampaignHoldMicros
				actualWallet = res.HoldMicros
			} else {
				var calcErr error
				actualBundle, actualCampaign, actualWallet, calcErr = catalog.ComputeBundleSettlementNormalized(
					capturedSpec, usage, capturedOffPeak, capturedEvalFlex,
				)
				if calcErr != nil {
					actualPoolUnits = res.HoldUnits
					actualBundle = res.HoldMicros
					actualCampaign = res.CampaignHoldMicros
					actualWallet = res.HoldMicros
				} else if capturedFunding == redisstate.FundingOSSBundle && capturedAllowance > 0 {
					u, uErr := catalog.USDToSharedPoolUnits(actualBundle, capturedAllowance)
					if uErr != nil {
						actualPoolUnits = res.HoldUnits
					} else {
						actualPoolUnits = u
					}
				}
			}
			completeReq := redisstate.BundleCompleteRequest{
				Subject:              capturedSubject,
				Nonce:                capturedNonce,
				Surface:              capturedSurface,
				ActualPoolUnits:      actualPoolUnits,
				ActualBundleMicros:   actualBundle,
				ActualCampaignMicros: actualCampaign,
				ActualWalletMicros:   actualWallet,
				VoidRequestCount:     false,
			}
			if _, cErr := quotaStore.Complete(context.Background(), completeReq); cErr != nil {
				quotaStore.EnqueueSettlementRetry(completeReq, cErr)
			}
			if ossCtrl != nil && catalog.IsOSSBundleClass(capturedSpec.Class) && (usage.HasUsage || actualCampaign > 0) {
				ossCtrl.DemandTracker().Record(routing.OSSDemandEvent{
					Model:             capturedSpec.CanonicalID,
					ModelClass:        string(capturedSpec.Class),
					SpendMicros:       actualCampaign,
					InputTokens:       int64(usage.InputTokens),
					CachedInputTokens: int64(usage.CachedInput),
					OutputTokens:      int64(usage.OutputTokens + usage.ReasoningTokens),
				})
			}
		})
	}

	capturedTranches := tranches
	capturedSeatExpTime := seatExpTime
	h.bundleSettleHooks.Store(capturedNonce, func() {
		settleFn()
		nowPost := quotaStore.ServerTime(context.Background())
		pKeyPost := catalog.BundlePeriodKeyForSchedule(nowPost, capturedPol.IsPromo, capturedTranches)
		wkPost, wkResetPost := catalog.BundleWeekWindowForScheduleWithExpiry(nowPost, capturedPol.IsPromo, capturedTranches, capturedSeatExpTime)
		h.populateBundleHeaders(context.Background(), rc, capturedSubject, capturedOrgID, capturedPol, capturedSpec, capturedFunding, redisstate.BundleStatusOK, nowPost, pKeyPost, wkPost, wkResetPost)
	})

	rc.AddFinalizer(func() {
		h.bundleSettleHooks.Delete(capturedNonce)
		settleFn()
	})

	return in.rawBody, selectedTargets, nil
}

func (h *Handlers) cancelBundleHoldWithRetry(subject, nonce string) {
	if h == nil || h.bundleQuota == nil {
		return
	}
	if _, err := h.bundleQuota.Cancel(context.Background(), subject, nonce); err != nil {
		h.bundleQuota.EnqueueSettlementRetry(redisstate.BundleCompleteRequest{
			Subject:          subject,
			Nonce:            nonce,
			VoidRequestCount: true,
		}, err)
	}
}

// admitBundleChatRequest enforces the config-driven bundle admission contract
// on POST /v1/chat/completions.
func (h *Handlers) admitBundleChatRequest(ctx context.Context, r *http.Request, rc *models.RequestContext, req *models.ChatCompletionRequest) ([]routing.OSSTarget, *models.APIError) {
	in := &bundleAdmissionInput{
		endpointType: "chat",
		chatReq:      req,
		media:        tokenizer.InspectChatMultimodal(req.Messages),
		estInput:     estimateBundleInputTokens(req),
	}
	_, targets, apiErr := h.admitBundleInference(ctx, r, rc, in)
	return targets, apiErr
}

// admitBundleAnthropicRequest enforces the exact same bundle admission + quota
// engine on POST /v1/messages (Claude Code).
func (h *Handlers) admitBundleAnthropicRequest(ctx context.Context, r *http.Request, rc *models.RequestContext, body []byte) ([]byte, []routing.OSSTarget, *models.APIError) {
	var probe struct {
		MaxTokens int `json:"max_tokens"`
	}
	_ = json.Unmarshal(body, &probe)
	media := tokenizer.InspectRawMultimodal(body)
	in := &bundleAdmissionInput{
		endpointType: "anthropic_messages",
		rawBody:      body,
		maxOutField:  "max_tokens",
		reqMaxOut:    probe.MaxTokens,
		media:        media,
		estInput:     estimateRawBodyInputTokens(body, media),
	}
	return h.admitBundleInference(ctx, r, rc, in)
}

func isNonNullRawJSON(raw json.RawMessage) bool {
	s := strings.TrimSpace(string(raw))
	return s != "" && s != "null"
}

var allowedAnthropicBundleKeys = map[string]bool{
	"model":              true,
	"messages":           true,
	"system":             true,
	"max_tokens":         true,
	"stop_sequences":     true,
	"stream":             true,
	"temperature":        true,
	"top_p":              true,
	"top_k":              true,
	"metadata":           true,
	"thinking":           true,
	"output_config":      true,
	"context_management": true,
	"cache_control":      true,
	"tools":              true,
	"tool_choice":        true,
	"service_tier":       true,
}

var deniedAnthropicBundleBetaPrefixes = []string{
	"web-search-",
	"web-fetch-",
	"code-execution-",
	"mcp-client-",
	"computer-use-",
	"fast-mode-",
	"context-1m-",
	"skills-",
	"agent-skills-",
	"advisor-tool-",
	"compact-",
}

// Note: prompt_cache_retention is intentionally omitted from allowedResponsesBundleKeys
// to preserve ZDR guarantees (never requesting extended upstream prompt retention).
var allowedResponsesBundleKeys = map[string]bool{
	"model":               true,
	"input":               true,
	"instructions":        true,
	"max_output_tokens":   true,
	"temperature":         true,
	"top_p":               true,
	"stream":              true,
	"stream_options":      true,
	"stop":                true,
	"seed":                true,
	"user":                true,
	"metadata":            true,
	"client_metadata":     true,
	"prompt_cache_key":    true,
	"safety_identifier":   true,
	"reasoning":           true,
	"text":                true,
	"truncation":          true,
	"parallel_tool_calls": true,
	"max_tool_calls":      true,
	"tools":               true,
	"tool_choice":         true,
	"store":               true,
	"service_tier":        true,
	"include":             true,
}

func validateBundleServiceTier(raw json.RawMessage, allowStandardOnly bool) *models.APIError {
	if !isNonNullRawJSON(raw) {
		return nil
	}
	var tier string
	if err := json.Unmarshal(raw, &tier); err != nil {
		return models.ErrBadRequest("unsupported_field_for_managed", "service_tier must be \"default\" or \"auto\" on bundle-funded requests")
	}
	switch strings.ToLower(strings.TrimSpace(tier)) {
	case "", "default", "auto":
		return nil
	case "standard_only":
		if allowStandardOnly {
			return nil
		}
	}
	return models.ErrBadRequest("unsupported_field_for_managed", fmt.Sprintf("service_tier %q is not available on bundle-funded requests", tier))
}

func validateBundleAnthropicBetaHeader(betaHeader string) *models.APIError {
	if strings.TrimSpace(betaHeader) == "" {
		return nil
	}
	for _, raw := range strings.Split(betaHeader, ",") {
		tok := strings.ToLower(strings.TrimSpace(raw))
		if tok == "" {
			continue
		}
		for _, pfx := range deniedAnthropicBundleBetaPrefixes {
			if strings.HasPrefix(tok, pfx) {
				return models.ErrBadRequest("unsupported_field_for_managed", fmt.Sprintf("anthropic-beta %q is not available on bundle-funded requests", strings.TrimSpace(raw)))
			}
		}
	}
	return nil
}

func validateBundleResponsesParams(body []byte) *models.APIError {
	if len(body) == 0 {
		return nil
	}
	var m map[string]json.RawMessage
	if err := json.Unmarshal(body, &m); err != nil || m == nil {
		return nil
	}
	for k, raw := range m {
		if !allowedResponsesBundleKeys[k] && isNonNullRawJSON(raw) {
			return models.ErrBadRequest("unsupported_field_for_managed", k+" is not available on bundle-funded requests")
		}
	}
	if apiErr := validateBundleServiceTier(m["service_tier"], false); apiErr != nil {
		return apiErr
	}
	if rawInclude := m["include"]; isNonNullRawJSON(rawInclude) {
		var inc []string
		if err := json.Unmarshal(rawInclude, &inc); err != nil {
			return models.ErrBadRequest("unsupported_field_for_managed", "include must contain only \"reasoning.encrypted_content\" on bundle-funded requests")
		}
		for i, item := range inc {
			if strings.ToLower(strings.TrimSpace(item)) != "reasoning.encrypted_content" {
				return models.ErrBadRequest("unsupported_field_for_managed", fmt.Sprintf("include[%d] %q is not available on bundle-funded requests", i, item))
			}
		}
	}
	if rawTools := m["tools"]; isNonNullRawJSON(rawTools) {
		var tools []struct {
			Type string `json:"type"`
		}
		if err := json.Unmarshal(rawTools, &tools); err != nil {
			return models.ErrBadRequest("unsupported_tool_for_bundle", "tools must be a list of function or custom tool definitions on bundle-funded requests")
		}
		for i, tool := range tools {
			switch strings.ToLower(strings.TrimSpace(tool.Type)) {
			case "function", "custom":
			default:
				return models.ErrBadRequest("unsupported_tool_for_bundle", fmt.Sprintf("tools[%d].type %q is not available on bundle-funded requests", i, tool.Type))
			}
		}
	}
	return nil
}

func validateBundleAnthropicContextManagement(raw json.RawMessage) *models.APIError {
	if !isNonNullRawJSON(raw) {
		return nil
	}
	var obj map[string]json.RawMessage
	if err := json.Unmarshal(raw, &obj); err != nil || obj == nil {
		return models.ErrBadRequest("unsupported_field_for_managed", "context_management must be an object containing only \"edits\" on bundle-funded requests")
	}
	for k := range obj {
		if k != "edits" {
			return models.ErrBadRequest("unsupported_field_for_managed", "context_management."+k+" is not available on bundle-funded requests")
		}
	}
	rawEdits, ok := obj["edits"]
	if !ok || !isNonNullRawJSON(rawEdits) {
		return models.ErrBadRequest("unsupported_field_for_managed", "context_management.edits must be an array of edit objects on bundle-funded requests")
	}
	var edits []map[string]json.RawMessage
	if err := json.Unmarshal(rawEdits, &edits); err != nil || edits == nil {
		return models.ErrBadRequest("unsupported_field_for_managed", "context_management.edits must be an array of edit objects on bundle-funded requests")
	}
	for i, edit := range edits {
		if edit == nil {
			return models.ErrBadRequest("unsupported_field_for_managed", fmt.Sprintf("context_management.edits[%d] must be an object on bundle-funded requests", i))
		}
		rawType, ok := edit["type"]
		if !ok || !isNonNullRawJSON(rawType) {
			return models.ErrBadRequest("unsupported_field_for_managed", fmt.Sprintf("context_management.edits[%d].type is required on bundle-funded requests", i))
		}
		var editType string
		if err := json.Unmarshal(rawType, &editType); err != nil {
			return models.ErrBadRequest("unsupported_field_for_managed", fmt.Sprintf("context_management.edits[%d].type must be a string on bundle-funded requests", i))
		}
		t := strings.ToLower(strings.TrimSpace(editType))
		if !strings.HasPrefix(t, "clear_tool_uses_") && !strings.HasPrefix(t, "clear_thinking_") {
			return models.ErrBadRequest("unsupported_field_for_managed", fmt.Sprintf("context_management.edits[%d].type %q is not available on bundle-funded requests", i, editType))
		}
	}
	return nil
}

func validateBundleAnthropicParams(body []byte, betaHeader string) *models.APIError {
	if apiErr := validateBundleAnthropicBetaHeader(betaHeader); apiErr != nil {
		return apiErr
	}
	if len(body) == 0 {
		return nil
	}
	var m map[string]json.RawMessage
	if err := json.Unmarshal(body, &m); err != nil || m == nil {
		return nil
	}
	for k, raw := range m {
		if !allowedAnthropicBundleKeys[k] && isNonNullRawJSON(raw) {
			return models.ErrBadRequest("unsupported_field_for_managed", k+" is not available on bundle-funded requests")
		}
	}
	if apiErr := validateBundleServiceTier(m["service_tier"], true); apiErr != nil {
		return apiErr
	}
	if apiErr := validateBundleAnthropicContextManagement(m["context_management"]); apiErr != nil {
		return apiErr
	}
	if rawTools := m["tools"]; isNonNullRawJSON(rawTools) {
		var tools []struct {
			Type string `json:"type"`
		}
		if err := json.Unmarshal(rawTools, &tools); err != nil {
			return models.ErrBadRequest("unsupported_tool_for_bundle", "tools must be a list of custom tool definitions on bundle-funded requests")
		}
		for i, tool := range tools {
			t := strings.ToLower(strings.TrimSpace(tool.Type))
			if t != "" && t != "custom" {
				return models.ErrBadRequest("unsupported_tool_for_bundle", fmt.Sprintf("tools[%d].type %q is not available on bundle-funded requests", i, tool.Type))
			}
		}
	}
	return nil
}

func rewriteRawJSONBoolField(body []byte, field string, val bool) []byte {
	var m map[string]json.RawMessage
	if err := json.Unmarshal(body, &m); err != nil || m == nil {
		return body
	}
	if val {
		m[field] = json.RawMessage("true")
	} else {
		m[field] = json.RawMessage("false")
	}
	out, err := json.Marshal(m)
	if err != nil {
		return body
	}
	return out
}

// admitBundleResponsesRequest enforces the exact same bundle admission + quota
// engine on POST /v1/responses (Codex CLI).
func (h *Handlers) admitBundleResponsesRequest(ctx context.Context, r *http.Request, rc *models.RequestContext, body []byte) ([]byte, []routing.OSSTarget, *models.APIError) {
	var probe struct {
		MaxOutputTokens int   `json:"max_output_tokens"`
		Background      *bool `json:"background"`
	}
	_ = json.Unmarshal(body, &probe)
	if probe.Background != nil && *probe.Background {
		if _, ok := h.resolveBundleEntitlement(r, rc); ok {
			return body, nil, &models.APIError{
				Status:  http.StatusBadRequest,
				Type:    models.ErrTypeInvalidRequest,
				Code:    "bundle_background_not_allowed",
				Message: "background=true responses are not supported on bundle funding",
			}
		}
	}
	media := tokenizer.InspectRawMultimodal(body)
	in := &bundleAdmissionInput{
		endpointType: "responses",
		rawBody:      body,
		maxOutField:  "max_output_tokens",
		reqMaxOut:    probe.MaxOutputTokens,
		media:        media,
		estInput:     estimateRawBodyInputTokens(body, media),
	}
	updated, targets, apiErr := h.admitBundleInference(ctx, r, rc, in)
	if apiErr == nil && models.BundleZDR(rc) && len(updated) > 0 {
		updated = rewriteRawJSONBoolField(updated, "store", false)
	}
	return updated, targets, apiErr
}

// finalizeBundleHeadersBeforeWrite runs on non-streaming 200 OK right before
// writing HTTP response headers so X-Omega-Bundle-* headers reflect exact
// post-settlement usage.
func (h *Handlers) finalizeBundleHeadersBeforeWrite(rc *models.RequestContext) {
	if h == nil || rc == nil || rc.IsStream {
		return
	}
	nonce := rc.Metadata[metaBundleNonce]
	if nonce == "" {
		return
	}
	if fn, ok := h.bundleSettleHooks.LoadAndDelete(nonce); ok {
		if hook, ok := fn.(func()); ok && hook != nil {
			hook()
		}
	}
}

// populateBundleHeaders reads a live pruned UsageSnapshot and buffers
// X-Omega-Bundle-* (and Retry-After on 429 window denials) onto rc.
func (h *Handlers) populateBundleHeaders(
	ctx context.Context,
	rc *models.RequestContext,
	subject, orgID string,
	pol catalog.BundleTierPolicy,
	spec catalog.BundleModelSpec,
	funding string,
	status string,
	now time.Time,
	periodKey string,
	weekKey string,
	weekResetsAt time.Time,
) {
	if h == nil || rc == nil {
		return
	}
	rc.SetResponseHeader(headerOmegaBundleTier, string(pol.Tier))
	if funding != "" {
		rc.SetResponseHeader(headerOmegaBundleFunding, funding)
	}
	if h.bundleQuota == nil {
		return
	}

	q := redisstate.BundleUsageQuery{
		Subject:                  subject,
		OrgID:                    orgID,
		PeriodKey:                periodKey,
		WeekKey:                  weekKey,
		WeekResetsAt:             weekResetsAt,
		DayKey:                   now.UTC().Format("2006-01-02"),
		OSSPoolWin5hLimitUnits:   pol.OSSWindow5hCapUnits(),
		OSSPoolWeeklyLimitUnits:  pol.OSSWindowWeeklyCapUnits(),
		OSSWeeklyCOGSLimitMicros: pol.WeeklyCOGSCapMicros,
		Window5hReqsLimit:        pol.Window5hRequestLimit,
		DailyRequestsLimit:       pol.DailyRequestLimit,
	}
	if funding == redisstate.FundingAllModelsBundle || spec.Class == catalog.BundleClassFrontier {
		q.Model = "frontier"
		q.Window5hScope = "frontier"
		if pol.FrontierPoolMonthlyMicros > 0 {
			if pol.FrontierWindow5hBps > 0 {
				q.FrontierWin5hLimitMicros = (pol.FrontierPoolMonthlyMicros * pol.FrontierWindow5hBps) / 10000
			}
			if pol.FrontierWindowWeeklyBps > 0 {
				q.FrontierWeeklyLimitMicros = (pol.FrontierPoolMonthlyMicros * pol.FrontierWindowWeeklyBps) / 10000
			}
		}
	} else {
		q.Model = spec.CanonicalID
		q.Window5hScope = "oss"
	}

	snap, err := h.bundleQuota.UsageSnapshot(ctx, q)
	if err != nil {
		return
	}

	if snap.Window5hPct != nil {
		rc.SetResponseHeader(headerOmegaBundle5hPct, formatBundlePct(*snap.Window5hPct))
		if snap.Window5hResetsAt != "" {
			rc.SetResponseHeader(headerOmegaBundle5hReset, snap.Window5hResetsAt)
		}
	}
	if snap.WindowWeeklyPct != nil {
		rc.SetResponseHeader(headerOmegaBundleWeeklyPct, formatBundlePct(*snap.WindowWeeklyPct))
	}
	if snap.WindowWeeklyResetsAt != "" {
		rc.SetResponseHeader(headerOmegaBundleWeeklyReset, snap.WindowWeeklyResetsAt)
	}
	if retrySec := computeBundleRetryAfterSeconds(status, snap, now); retrySec > 0 {
		rc.SetResponseHeader("Retry-After", strconv.Itoa(retrySec))
	}
}

func formatBundlePct(pct float64) string {
	return strconv.FormatFloat(math.Round(pct*100)/100, 'f', -1, 64)
}

func computeBundleRetryAfterSeconds(status string, snap redisstate.BundleUsageSnapshot, now time.Time) int {
	nowUTC := now.UTC()
	ceilSec := func(target time.Time) int {
		d := target.UTC().Sub(nowUTC)
		if d <= 0 {
			return 1
		}
		sec := int(math.Ceil(d.Seconds()))
		if sec < 1 {
			return 1
		}
		return sec
	}
	switch status {
	case redisstate.BundleStatusWindow5hExhausted:
		if t, err := time.Parse(time.RFC3339, snap.Window5hResetsAt); err == nil {
			return ceilSec(t)
		}
		return int((5 * time.Hour).Seconds())
	case redisstate.BundleStatusWindowWeeklyExhausted:
		if t, err := time.Parse(time.RFC3339, snap.WindowWeeklyResetsAt); err == nil {
			return ceilSec(t)
		}
		return 3600
	case redisstate.BundleStatusDailyRequestsExhausted:
		nextDay := time.Date(nowUTC.Year(), nowUTC.Month(), nowUTC.Day()+1, 0, 0, 0, 0, time.UTC)
		return ceilSec(nextDay)
	case redisstate.BundleStatusSlowLaneRateLimited:
		return 60
	case redisstate.BundleStatusConcurrencyExceeded:
		return 5
	default:
		return 0
	}
}

// applyBundleResponseHeaders copies buffered X-Omega-Bundle-* and Retry-After
// headers from rc onto w on failure/429 responses.
func applyBundleResponseHeaders(dst http.Header, rc *models.RequestContext) {
	if dst == nil || rc == nil {
		return
	}
	for _, hdr := range rc.ResponseHeaders() {
		lower := strings.ToLower(hdr.Name)
		if strings.HasPrefix(lower, "x-omega-bundle-") || lower == "retry-after" {
			dst.Set(hdr.Name, hdr.Value)
		}
	}
}

func extractBundleNormalizedUsage(rc *models.RequestContext) catalog.BundleNormalizedUsage {
	if rc == nil || rc.Response == nil || rc.Response.Usage == nil {
		return catalog.BundleNormalizedUsage{}
	}
	return catalog.NormalizeBundleUsage(rc.Response.Usage)
}

func newBundleNonce(reqID string) string {
	var b [8]byte
	_, _ = rand.Read(b[:])
	if reqID != "" {
		return reqID + "-" + hex.EncodeToString(b[:])
	}
	return "bnd-" + hex.EncodeToString(b[:])
}

func bundleQuotaUnavailableError() *models.APIError {
	return &models.APIError{
		Status:  http.StatusServiceUnavailable,
		Type:    models.ErrTypeServer,
		Code:    "bundle_quota_unavailable",
		Message: "Bundle quota ledger is unavailable; failing closed",
	}
}

func ossPoolUnavailableError(err error) *models.APIError {
	msg := "All ZDR OSS targets are unavailable; OSS-funded requests never fail over to proprietary models"
	if err != nil {
		msg = err.Error()
	}
	return &models.APIError{
		Status:  http.StatusServiceUnavailable,
		Type:    models.ErrTypeServer,
		Code:    "oss_pool_unavailable",
		Message: msg,
	}
}

func bundleReserveRefusalError(res redisstate.BundleReserveResult) *models.APIError {
	switch res.Status {
	case redisstate.BundleStatusRevoked:
		return &models.APIError{
			Status:  http.StatusForbidden,
			Type:    models.ErrTypePermission,
			Code:    "bundle_revoked",
			Message: "Bundle entitlement has been revoked",
		}
	case redisstate.BundleStatusPromoExpired:
		return &models.APIError{
			Status:  http.StatusForbidden,
			Type:    models.ErrTypePermission,
			Code:    "promo_expired",
			Message: "Promotional bundle grant has expired; upgrade to a paid subscription to continue",
		}
	case redisstate.BundleStatusPromoFrozen:
		return &models.APIError{
			Status:  http.StatusServiceUnavailable,
			Type:    models.ErrTypeServer,
			Code:    "promo_frozen",
			Message: "Promotional bundle access is temporarily paused",
		}
	case redisstate.BundleStatusCampaignCapExhausted:
		return &models.APIError{
			Status:  http.StatusTooManyRequests,
			Type:    models.ErrTypeInsufficientQuota,
			Code:    "campaign_cap_exhausted",
			Message: "Global promotional campaign budget cap has been reached",
		}
	case redisstate.BundleStatusConcurrencyExceeded, redisstate.BundleStatusSlowLaneRateLimited:
		return &models.APIError{
			Status:  http.StatusTooManyRequests,
			Type:    models.ErrTypeRateLimit,
			Code:    res.Status,
			Message: fmt.Sprintf("Bundle concurrency or rate limit reached (%s)", res.Status),
		}
	default:
		return &models.APIError{
			Status:  http.StatusTooManyRequests,
			Type:    models.ErrTypeInsufficientQuota,
			Code:    res.Status,
			Message: fmt.Sprintf("Bundle quota exhausted (%s: available=%d required=%d)", res.Status, res.AvailableMicros, res.RequiredMicros),
		}
	}
}

// enforceOSSFailoverIsolation checks whether a resolved failover target is
// permitted for an OSS-bundle / free-taste funded request. Never permits
// failover to proprietary providers (OpenAI, Anthropic, Bedrock, Gemini, Vertex, etc.).
func (h *Handlers) enforceOSSFailoverIsolation(rc *models.RequestContext, providerID, model string) error {
	if rc == nil {
		return nil
	}
	funding := rc.Metadata[metaBundleFundingSource]
	if !routing.IsBundleOSSFunding(funding) {
		return nil
	}
	provType := ""
	if h != nil && h.registry != nil {
		if p, ok := h.registry.GetProvider(providerID); ok && p != nil {
			if src, ok := p.(providers.ReportedCostSource); ok {
				provType = src.ConfiguredType()
			}
			if provType == "" {
				provType = p.ID()
			}
		}
	}
	if routing.IsProprietaryProvider(providerID, provType) || routing.IsProprietaryModel(model) {
		slog.Warn("blocked OSS bundle failover to proprietary provider/model",
			"funding", funding, "provider", providerID, "provider_type", provType, "model", model)
		return ossPoolUnavailableError(fmt.Errorf("%w: blocked failover from %s to %q (%s)",
			routing.ErrOSSProprietaryFailoverBlocked, funding, providerID, model))
	}
	return nil
}
