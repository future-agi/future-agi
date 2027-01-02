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
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/oklog/ulid/v2"
	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

const (
	deviceAuthDefaultTTL      = 10 * time.Minute
	deviceAuthPollIntervalSec = 2
	deviceAuthSlowDownSec     = 5
	deviceAuthMaxPending      = 10000
	deviceAuthDefaultTokenTTL = 1 * time.Hour
	deviceAuthMaxTokenTTL     = 24 * time.Hour
	deviceAuthStartRateMax    = 30
	deviceAuthStartRateWindow = time.Minute
)

const deviceUserCodeAlphabet = "BCDFGHJKLMNPQRSTVWXZ23456789"

var (
	deviceOrgIDRE  = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)
	deviceUserIDRE = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._@|+=-]{0,127}$`)
)

type deviceAuthUserProfile struct {
	ID    string `json:"id"`
	Email string `json:"email"`
	Name  string `json:"name"`
}

type deviceAuthOrgProfile struct {
	ID   string `json:"id"`
	Name string `json:"name"`
	Plan string `json:"plan,omitempty"`
}

type deviceAuthRecord struct {
	DeviceHash  string                `json:"device_hash"`
	UserCode    string                `json:"user_code"`
	Status      string                `json:"status"` // pending, approved, denied
	CreatedAt   time.Time             `json:"created_at"`
	ExpiresAt   time.Time             `json:"expires_at"`
	LastPollAt  time.Time             `json:"last_poll_at,omitempty"`
	IntervalSec int                   `json:"interval_sec"`
	AccessToken string                `json:"access_token,omitempty"`
	TokenExpAt  time.Time             `json:"token_exp_at,omitempty"`
	User        deviceAuthUserProfile `json:"user,omitempty"`
	Org         deviceAuthOrgProfile  `json:"org,omitempty"`
	Plan        string                `json:"plan,omitempty"`
	KeyID       string                `json:"key_id,omitempty"`
	Groups      []string              `json:"groups,omitempty"`
}

type deviceAuthStore struct {
	redis  *redisstate.Client
	prefix string
	now    func() time.Time

	mu       sync.Mutex
	byHash   map[string]*deviceAuthRecord
	byUser   map[string]string // normalized user_code -> device_hash
	rateByIP map[string][]time.Time
}

func newDeviceAuthStore(rc *redisstate.Client, prefix string) *deviceAuthStore {
	if prefix == "" {
		prefix = "agentcc:"
	}
	return &deviceAuthStore{
		redis:    rc,
		prefix:   prefix + "device_auth:v1:",
		now:      func() time.Time { return time.Now().UTC() },
		byHash:   make(map[string]*deviceAuthRecord),
		byUser:   make(map[string]string),
		rateByIP: make(map[string][]time.Time),
	}
}

func hashDeviceCode(code string) string {
	sum := sha256.Sum256([]byte("agentcc-device-code-v1\x00" + code))
	return hex.EncodeToString(sum[:])
}

func normalizeUserCode(raw string) string {
	s := strings.ToUpper(strings.TrimSpace(raw))
	s = strings.ReplaceAll(s, "-", "")
	s = strings.ReplaceAll(s, " ", "")
	return s
}

func formatUserCode(norm string) string {
	if len(norm) == 8 {
		return norm[:4] + "-" + norm[4:]
	}
	return norm
}

func generateDeviceAndUserCodes() (deviceCode, userCodeFormatted, userCodeNorm string, err error) {
	var raw [32]byte
	if _, err = rand.Read(raw[:]); err != nil {
		return "", "", "", err
	}
	deviceCode = "fidc_" + base64.RawURLEncoding.EncodeToString(raw[:])

	var ub [8]byte
	if _, err = rand.Read(ub[:]); err != nil {
		return "", "", "", err
	}
	var b strings.Builder
	for _, v := range ub {
		b.WriteByte(deviceUserCodeAlphabet[int(v)%len(deviceUserCodeAlphabet)])
	}
	userCodeNorm = b.String()
	userCodeFormatted = formatUserCode(userCodeNorm)
	return deviceCode, userCodeFormatted, userCodeNorm, nil
}

func (st *deviceAuthStore) allowStartIP(ip string) bool {
	if ip == "" {
		ip = "unknown"
	}
	now := st.now()
	cutoff := now.Add(-deviceAuthStartRateWindow)
	st.mu.Lock()
	defer st.mu.Unlock()
	hist := st.rateByIP[ip]
	kept := hist[:0]
	for _, ts := range hist {
		if ts.After(cutoff) {
			kept = append(kept, ts)
		}
	}
	if len(kept) >= deviceAuthStartRateMax {
		st.rateByIP[ip] = kept
		return false
	}
	st.rateByIP[ip] = append(kept, now)
	return true
}

func (st *deviceAuthStore) sweepLocked(now time.Time) {
	for h, rec := range st.byHash {
		if !now.Before(rec.ExpiresAt) {
			delete(st.byUser, normalizeUserCode(rec.UserCode))
			delete(st.byHash, h)
		}
	}
}

func (st *deviceAuthStore) put(ctx context.Context, rec *deviceAuthRecord) error {
	now := st.now()
	ttl := rec.ExpiresAt.Sub(now)
	if ttl <= 0 {
		ttl = time.Second
	}
	if st.redis != nil && st.redis.Redis() != nil {
		raw, err := json.Marshal(rec)
		if err != nil {
			return err
		}
		pipe := st.redis.Redis().Pipeline()
		pipe.Set(ctx, st.prefix+"code:"+rec.DeviceHash, raw, ttl)
		pipe.Set(ctx, st.prefix+"user:"+normalizeUserCode(rec.UserCode), rec.DeviceHash, ttl)
		_, err = pipe.Exec(ctx)
		return err
	}
	st.mu.Lock()
	defer st.mu.Unlock()
	st.sweepLocked(now)
	if len(st.byHash) >= deviceAuthMaxPending {
		return models.ErrServiceUnavailable("too many pending device sign-in requests")
	}
	cp := *rec
	st.byHash[rec.DeviceHash] = &cp
	st.byUser[normalizeUserCode(rec.UserCode)] = rec.DeviceHash
	return nil
}

func (st *deviceAuthStore) updateByUserCode(ctx context.Context, userCode string, mutate func(*deviceAuthRecord) error) (*deviceAuthRecord, bool, error) {
	norm := normalizeUserCode(userCode)
	if norm == "" {
		return nil, false, nil
	}
	now := st.now()
	if st.redis != nil && st.redis.Redis() != nil {
		hash, err := st.redis.Redis().Get(ctx, st.prefix+"user:"+norm).Result()
		if err == redis.Nil {
			return nil, false, nil
		}
		if err != nil {
			return nil, false, err
		}
		raw, err := st.redis.Redis().Get(ctx, st.prefix+"code:"+hash).Bytes()
		if err == redis.Nil {
			return nil, false, nil
		}
		if err != nil {
			return nil, false, err
		}
		var rec deviceAuthRecord
		if err := json.Unmarshal(raw, &rec); err != nil {
			return nil, false, err
		}
		if !now.Before(rec.ExpiresAt) || rec.Status != "pending" {
			return nil, false, nil
		}
		if err := mutate(&rec); err != nil {
			return nil, true, err
		}
		updated, err := json.Marshal(&rec)
		if err != nil {
			return nil, true, err
		}
		ttl := rec.ExpiresAt.Sub(now)
		if ttl < time.Second {
			ttl = time.Second
		}
		pipe := st.redis.Redis().Pipeline()
		pipe.Set(ctx, st.prefix+"code:"+hash, updated, ttl)
		pipe.Del(ctx, st.prefix+"user:"+norm)
		if _, err := pipe.Exec(ctx); err != nil {
			return nil, true, err
		}
		return &rec, true, nil
	}

	st.mu.Lock()
	defer st.mu.Unlock()
	st.sweepLocked(now)
	hash, ok := st.byUser[norm]
	if !ok {
		return nil, false, nil
	}
	rec, ok := st.byHash[hash]
	if !ok || !now.Before(rec.ExpiresAt) || rec.Status != "pending" {
		return nil, false, nil
	}
	if err := mutate(rec); err != nil {
		return nil, true, err
	}
	delete(st.byUser, norm)
	cp := *rec
	return &cp, true, nil
}

// poll atomically checks and, when approved or denied, consumes the device record.
func (st *deviceAuthStore) poll(ctx context.Context, deviceCode string) (rec *deviceAuthRecord, slowDown bool, found bool, err error) {
	hash := hashDeviceCode(deviceCode)
	now := st.now()
	if st.redis != nil && st.redis.Redis() != nil {
		key := st.prefix + "code:" + hash
		raw, err := st.redis.Redis().Get(ctx, key).Bytes()
		if err == redis.Nil {
			return nil, false, false, nil
		}
		if err != nil {
			return nil, false, false, err
		}
		var r deviceAuthRecord
		if err := json.Unmarshal(raw, &r); err != nil {
			return nil, false, false, err
		}
		if !now.Before(r.ExpiresAt) {
			_ = st.redis.Redis().Del(ctx, key).Err()
			return nil, false, false, nil
		}
		if r.Status == "approved" || r.Status == "denied" {
			// Atomic single-use consume via GETDEL so concurrent polls cannot
			// mint/receive the same approved access token twice.
			consumed, delErr := st.redis.Redis().GetDel(ctx, key).Bytes()
			if delErr == redis.Nil {
				return nil, false, false, nil
			}
			if delErr != nil {
				return nil, false, false, delErr
			}
			var final deviceAuthRecord
			if err := json.Unmarshal(consumed, &final); err != nil {
				return nil, false, false, err
			}
			return &final, false, true, nil
		}
		if !r.LastPollAt.IsZero() && now.Sub(r.LastPollAt) < time.Duration(r.IntervalSec)*time.Second {
			r.IntervalSec = deviceAuthSlowDownSec
			slowDown = true
		}
		r.LastPollAt = now
		if updated, err := json.Marshal(&r); err == nil {
			if ttl := r.ExpiresAt.Sub(now); ttl > 0 {
				_ = st.redis.Redis().Set(ctx, key, updated, ttl).Err()
			}
		}
		return &r, slowDown, true, nil
	}

	st.mu.Lock()
	defer st.mu.Unlock()
	st.sweepLocked(now)
	r, ok := st.byHash[hash]
	if !ok || !now.Before(r.ExpiresAt) {
		return nil, false, false, nil
	}
	if r.Status == "approved" || r.Status == "denied" {
		cp := *r
		delete(st.byHash, hash)
		delete(st.byUser, normalizeUserCode(r.UserCode))
		return &cp, false, true, nil
	}
	if !r.LastPollAt.IsZero() && now.Sub(r.LastPollAt) < time.Duration(r.IntervalSec)*time.Second {
		r.IntervalSec = deviceAuthSlowDownSec
		slowDown = true
	}
	r.LastPollAt = now
	cp := *r
	return &cp, slowDown, true, nil
}

func (s *Server) deviceVerificationBaseURI() string {
	if v := strings.TrimRight(strings.TrimSpace(os.Getenv("AGENTCC_DEVICE_VERIFICATION_URI")), "/"); v != "" {
		return v
	}
	if s != nil && s.cfg != nil {
		if base := strings.TrimRight(strings.TrimSpace(s.cfg.MCP.Django.BaseURL), "/"); base != "" {
			return base + "/auth/device"
		}
	}
	return "https://app.futureagi.com/auth/device"
}

func (s *Server) devicePublicGatewayURL() string {
	if s != nil && s.cfg != nil {
		if pub := strings.TrimRight(strings.TrimSpace(s.cfg.MCP.PublicURL), "/"); pub != "" {
			return pub
		}
	}
	return ""
}

func signHS256TUIJWT(secret string, claims map[string]any) (string, error) {
	hdrJSON, err := json.Marshal(map[string]string{"alg": "HS256", "typ": "JWT"})
	if err != nil {
		return "", err
	}
	payloadJSON, err := json.Marshal(claims)
	if err != nil {
		return "", err
	}
	hdr := base64.RawURLEncoding.EncodeToString(hdrJSON)
	payload := base64.RawURLEncoding.EncodeToString(payloadJSON)
	signingInput := hdr + "." + payload
	mac := hmac.New(sha256.New, []byte(secret))
	_, _ = mac.Write([]byte(signingInput))
	sig := base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
	return signingInput + "." + sig, nil
}

// registerDeviceAuthRoutes registers the RFC 8628 device authorization grant
// endpoints consumed by Omega TUI (`omega login --device`) and `fagi login`,
// along with admin-authenticated control-plane approval/denial callbacks.
func (s *Server) registerDeviceAuthRoutes(router *Router) {
	prefix := "agentcc:"
	if s != nil && s.cfg != nil && s.cfg.Redis.Prefix != "" {
		prefix = s.cfg.Redis.Prefix
	}
	store := newDeviceAuthStore(s.stateRedisClient, prefix)

	public := RouteInspection{Auth: inspectionAuthPublic}
	admin := RouteInspection{Auth: inspectionAuthAdmin}

	router.handleInspected("POST", "/v1/auth/device/start", "", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if !store.allowStartIP(middleware.ClientIP(r)) {
			w.Header().Set("Retry-After", "60")
			models.WriteError(w, &models.APIError{Status: http.StatusTooManyRequests, Type: models.ErrTypeRateLimit, Code: "rate_limited", Message: "too many device login attempts; please retry shortly", RetryAfter: "60"})
			return
		}
		deviceCode, userCode, _, err := generateDeviceAndUserCodes()
		if err != nil {
			models.WriteError(w, models.ErrInternal("unable to generate device login code"))
			return
		}
		now := store.now()
		rec := &deviceAuthRecord{
			DeviceHash:  hashDeviceCode(deviceCode),
			UserCode:    userCode,
			Status:      "pending",
			CreatedAt:   now,
			ExpiresAt:   now.Add(deviceAuthDefaultTTL),
			IntervalSec: deviceAuthPollIntervalSec,
		}
		if err := store.put(r.Context(), rec); err != nil {
			var apiErr *models.APIError
			if errors.As(err, &apiErr) {
				models.WriteError(w, apiErr)
				return
			}
			models.WriteError(w, models.ErrServiceUnavailable("device login store temporarily unavailable"))
			return
		}
		verifyURI := s.deviceVerificationBaseURI()
		verifyComplete := verifyURI + "?user_code=" + url.QueryEscape(userCode)
		expiresIn := int(deviceAuthDefaultTTL.Seconds())
		writeJSON(w, http.StatusOK, map[string]any{
			"deviceCode":                deviceCode,
			"device_code":               deviceCode,
			"userCode":                  userCode,
			"user_code":                 userCode,
			"verificationUri":           verifyURI,
			"verification_uri":          verifyURI,
			"verificationUriComplete":   verifyComplete,
			"verification_uri_complete": verifyComplete,
			"expiresIn":                 expiresIn,
			"expires_in":                expiresIn,
			"interval":                  deviceAuthPollIntervalSec,
		})
	}, public)

	router.handleInspected("POST", "/v1/auth/device/poll", "", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		var body struct {
			DeviceCode      string `json:"deviceCode"`
			DeviceCodeSnake string `json:"device_code"`
		}
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&body); err != nil {
			models.WriteError(w, bodyReadRefusal(err, "invalid_json", "request body must be valid JSON"))
			return
		}
		code := strings.TrimSpace(body.DeviceCode)
		if code == "" {
			code = strings.TrimSpace(body.DeviceCodeSnake)
		}
		if code == "" || len(code) > 256 {
			writeJSON(w, http.StatusBadRequest, map[string]any{
				"status": "invalid",
				"error":  "invalid_request",
			})
			return
		}
		rec, slowDown, found, err := store.poll(r.Context(), code)
		if err != nil {
			models.WriteError(w, models.ErrServiceUnavailable("device login store temporarily unavailable"))
			return
		}
		if !found || rec == nil {
			writeJSON(w, http.StatusGone, map[string]any{
				"status": "expired",
				"error":  "expired_token",
			})
			return
		}
		switch rec.Status {
		case "pending":
			errCode := "authorization_pending"
			if slowDown {
				errCode = "slow_down"
			}
			writeJSON(w, http.StatusAccepted, map[string]any{
				"status":   "authorization_pending",
				"error":    errCode,
				"interval": rec.IntervalSec,
			})
		case "denied":
			writeJSON(w, http.StatusForbidden, map[string]any{
				"status": "invalid",
				"error":  "access_denied",
			})
		case "approved":
			now := store.now()
			expiresIn := int(rec.TokenExpAt.Sub(now).Seconds())
			if expiresIn < 0 {
				expiresIn = 0
			}
			resp := map[string]any{
				"status":       "approved",
				"accessToken":  rec.AccessToken,
				"access_token": rec.AccessToken,
				"tokenType":    "Bearer",
				"token_type":   "Bearer",
				"expiresIn":    expiresIn,
				"expires_in":   expiresIn,
				"user":         rec.User,
				"org":          rec.Org,
				"plan":         rec.Plan,
				"mcp":          s.callerMCPDiscovery(rec.Org.ID, rec.KeyID, rec.User.ID, rec.Groups, nil),
			}
			if !rec.TokenExpAt.IsZero() {
				expStr := rec.TokenExpAt.UTC().Format(time.RFC3339)
				resp["expiresAt"] = expStr
				resp["expires_at"] = expStr
			}
			if gwURL := s.devicePublicGatewayURL(); gwURL != "" {
				resp["gatewayUrl"] = gwURL
				resp["gateway_url"] = gwURL
			}
			writeJSON(w, http.StatusOK, resp)
		default:
			writeJSON(w, http.StatusGone, map[string]any{
				"status": "expired",
				"error":  "expired_token",
			})
		}
	}, public)

	router.handleInspected("POST", "/-/auth/device/approve", "", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if !s.checkAdminAuth(w, r) {
			return
		}
		var req struct {
			UserCode    string   `json:"user_code"`
			OrgID       string   `json:"org_id"`
			OrgName     string   `json:"org_name"`
			UserID      string   `json:"user_id"`
			Email       string   `json:"email"`
			Name        string   `json:"name"`
			Plan        string   `json:"plan"`
			BundleTier  string   `json:"bundle_tier"`
			BillingMode string   `json:"billing_mode"`
			Groups      []string `json:"groups"`
			ExpiresIn   int      `json:"expires_in"`
			AccessToken string   `json:"access_token"`
		}
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 16384)).Decode(&req); err != nil {
			models.WriteError(w, bodyReadRefusal(err, "invalid_json", "request body must be valid JSON"))
			return
		}
		orgID := strings.TrimSpace(req.OrgID)
		userID := strings.TrimSpace(req.UserID)
		if normalizeUserCode(req.UserCode) == "" || !deviceOrgIDRE.MatchString(orgID) || !deviceUserIDRE.MatchString(userID) {
			models.WriteError(w, models.ErrBadRequest("invalid_device_approval", "valid user_code, org_id, and user_id are required"))
			return
		}
		ttl := deviceAuthDefaultTokenTTL
		if req.ExpiresIn > 0 {
			ttl = time.Duration(req.ExpiresIn) * time.Second
			if ttl > deviceAuthMaxTokenTTL {
				ttl = deviceAuthMaxTokenTTL
			}
		}
		now := store.now()
		expAt := now.Add(ttl)
		token := strings.TrimSpace(req.AccessToken)
		keyID := "tui_" + orgID + ":" + userID
		groups := sanitizeTUIGroups(req.Groups)
		if token == "" {
			secret := s.tuiJWTSecret(s.cfg)
			if len(secret) < 16 {
				models.WriteError(w, models.ErrServiceUnavailable("TUI JWT signing secret is not configured"))
				return
			}
			tier := strings.TrimSpace(req.BundleTier)
			if tier == "" {
				tier = "free"
			}
			claims := map[string]any{
				"sub":         userID,
				"org_id":      orgID,
				"user_id":     userID,
				"bundle_tier": tier,
				"fam":         "fam_" + ulid.Make().String(),
				"iat":         now.Unix(),
				"nbf":         now.Unix(),
				"exp":         expAt.Unix(),
			}
			if bm := strings.TrimSpace(req.BillingMode); bm != "" {
				claims["billing_mode"] = bm
			}
			if len(groups) > 0 {
				claims["groups"] = groups
			}
			if iss := strings.TrimSpace(os.Getenv("AGENTCC_TUI_JWT_ISSUER")); iss != "" {
				claims["iss"] = iss
			}
			var err error
			token, err = signHS256TUIJWT(secret, claims)
			if err != nil {
				models.WriteError(w, models.ErrInternal("failed to mint device session token"))
				return
			}
		}
		orgName := strings.TrimSpace(req.OrgName)
		if orgName == "" {
			orgName = orgID
		}
		plan := strings.TrimSpace(req.Plan)
		if plan == "" {
			plan = strings.TrimSpace(req.BundleTier)
		}
		_, found, err := store.updateByUserCode(r.Context(), req.UserCode, func(rec *deviceAuthRecord) error {
			rec.Status = "approved"
			rec.AccessToken = token
			rec.TokenExpAt = expAt
			rec.KeyID = keyID
			rec.Groups = groups
			rec.Plan = plan
			rec.User = deviceAuthUserProfile{
				ID:    userID,
				Email: strings.TrimSpace(req.Email),
				Name:  strings.TrimSpace(req.Name),
			}
			rec.Org = deviceAuthOrgProfile{
				ID:   orgID,
				Name: orgName,
				Plan: plan,
			}
			return nil
		})
		if err != nil {
			models.WriteError(w, models.ErrServiceUnavailable("device login store temporarily unavailable"))
			return
		}
		if !found {
			models.WriteError(w, models.ErrNotFound("device_code_not_found", "device code is invalid, expired, or already used"))
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"status":     "approved",
			"org_id":     orgID,
			"user_id":    userID,
			"expires_at": expAt.UTC().Format(time.RFC3339),
		})
	}, admin)

	router.handleInspected("POST", "/-/auth/device/deny", "", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if !s.checkAdminAuth(w, r) {
			return
		}
		var req struct {
			UserCode string `json:"user_code"`
		}
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&req); err != nil {
			models.WriteError(w, bodyReadRefusal(err, "invalid_json", "request body must be valid JSON"))
			return
		}
		if normalizeUserCode(req.UserCode) == "" {
			models.WriteError(w, models.ErrBadRequest("missing_user_code", "user_code is required"))
			return
		}
		_, found, err := store.updateByUserCode(r.Context(), req.UserCode, func(rec *deviceAuthRecord) error {
			rec.Status = "denied"
			return nil
		})
		if err != nil {
			models.WriteError(w, models.ErrServiceUnavailable("device login store temporarily unavailable"))
			return
		}
		if !found {
			models.WriteError(w, models.ErrNotFound("device_code_not_found", "device code is invalid, expired, or already used"))
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"status": "denied"})
	}, admin)
}
