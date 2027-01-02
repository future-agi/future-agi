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
	"net"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/oklog/ulid/v2"
	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

const (
	deviceAuthDefaultTTL       = 10 * time.Minute
	deviceAuthPollIntervalSec  = 2
	deviceAuthSlowDownSec      = 5
	deviceAuthMaxPending       = 10000
	deviceAuthDefaultTokenTTL  = 1 * time.Hour
	deviceAuthMaxTokenTTL      = 24 * time.Hour
	deviceAuthStartRateMax     = 30
	deviceAuthPollRateMax      = 120
	deviceAuthRateWindow       = time.Minute
	deviceAuthMaxRateIPs       = 10000
	deviceAuthMemSweepInterval = 10 * time.Second
	deviceAuthCASMaxAttempts   = 6
)

const deviceUserCodeAlphabet = "BCDFGHJKLMNPQRSTVWXZ23456789"

var (
	deviceOrgIDRE  = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)
	deviceUserIDRE = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._@|+=-]{0,127}$`)

	// deviceAuthPutScript atomically prunes expired pending device codes,
	// enforces the global pending cap in Redis, stores the code & user-code
	// lookup keys, and indexes the hash in the pending ZSET.
	deviceAuthPutScript = redis.NewScript(`
local codeKey = KEYS[1]
local userKey = KEYS[2]
local pendingKey = KEYS[3]
local hash = ARGV[1]
local raw = ARGV[2]
local ttlMs = tonumber(ARGV[3])
local nowUnix = tonumber(ARGV[4])
local expUnix = tonumber(ARGV[5])
local maxPending = tonumber(ARGV[6])

redis.call('ZREMRANGEBYSCORE', pendingKey, '-inf', nowUnix)
if redis.call('ZCARD', pendingKey) >= maxPending then
	return 0
end
redis.call('SET', codeKey, raw, 'PX', ttlMs)
redis.call('SET', userKey, hash, 'PX', ttlMs)
redis.call('ZADD', pendingKey, expUnix, hash)
local curTTL = redis.call('PTTL', pendingKey)
local wantTTL = ttlMs + 60000
if curTTL < wantTTL then
	redis.call('PEXPIRE', pendingKey, wantTTL)
end
return 1
`)

	// deviceAuthUpdateCASScript atomically transitions a pending record to
	// approved/denied only if its JSON bytes still match expectedRaw, preventing
	// lost updates against concurrent polls.
	deviceAuthUpdateCASScript = redis.NewScript(`
local codeKey = KEYS[1]
local userKey = KEYS[2]
local pendingKey = KEYS[3]
local expectedRaw = ARGV[1]
local updatedRaw = ARGV[2]
local ttlMs = tonumber(ARGV[3])
local hash = ARGV[4]

local cur = redis.call('GET', codeKey)
if cur ~= expectedRaw then
	return 0
end
redis.call('SET', codeKey, updatedRaw, 'PX', ttlMs)
redis.call('DEL', userKey)
redis.call('ZREM', pendingKey, hash)
return 1
`)

	// deviceAuthPollPendingCASScript updates last_poll_at / interval_sec ONLY if
	// the record has not changed concurrently (so a poll reading "pending" can
	// never overwrite an "approved" or "denied" transition).
	deviceAuthPollPendingCASScript = redis.NewScript(`
local codeKey = KEYS[1]
local expectedRaw = ARGV[1]
local updatedRaw = ARGV[2]
local ttlMs = tonumber(ARGV[3])

local cur = redis.call('GET', codeKey)
if cur ~= expectedRaw then
	return 0
end
redis.call('SET', codeKey, updatedRaw, 'PX', ttlMs)
return 1
`)

	// deviceAuthConsumeCASScript atomically verifies and deletes a terminal
	// (approved/denied) record so at most one concurrent poller can consume it.
	deviceAuthConsumeCASScript = redis.NewScript(`
local codeKey = KEYS[1]
local userKey = KEYS[2]
local pendingKey = KEYS[3]
local expectedRaw = ARGV[1]
local hash = ARGV[2]

local cur = redis.call('GET', codeKey)
if cur ~= expectedRaw then
	return 0
end
redis.call('DEL', codeKey)
redis.call('DEL', userKey)
redis.call('ZREM', pendingKey, hash)
return 1
`)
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

// deviceAuthRecord stores ONLY pending/approved identity metadata — never a
// plaintext live access token. TUI JWTs are minted on the fly at poll time.
type deviceAuthRecord struct {
	DeviceHash  string                `json:"device_hash"`
	UserCode    string                `json:"user_code"`
	Status      string                `json:"status"` // pending, approved, denied
	CreatedAt   time.Time             `json:"created_at"`
	ExpiresAt   time.Time             `json:"expires_at"`
	LastPollAt  time.Time             `json:"last_poll_at,omitempty"`
	IntervalSec int                   `json:"interval_sec"`
	TokenExpAt  time.Time             `json:"token_exp_at,omitempty"`
	FamilyID    string                `json:"family_id,omitempty"`
	BundleTier  string                `json:"bundle_tier,omitempty"`
	BillingMode string                `json:"billing_mode,omitempty"`
	User        deviceAuthUserProfile `json:"user,omitempty"`
	Org         deviceAuthOrgProfile  `json:"org,omitempty"`
	Plan        string                `json:"plan,omitempty"`
	KeyID       string                `json:"key_id,omitempty"`
	Groups      []string              `json:"groups,omitempty"`
}

// deviceAuthStore persists RFC 8628 device sessions. Multi-replica deployments
// MUST configure shared Redis (enforced fail-closed when cluster.enabled=true);
// the in-memory maps exist strictly for single-node dev/test use.
type deviceAuthStore struct {
	redis  *redisstate.Client
	prefix string
	now    func() time.Time

	mu            sync.Mutex
	byHash        map[string]*deviceAuthRecord
	byUser        map[string]string // normalized user_code -> device_hash
	rateByIP      map[string][]time.Time
	lastSweep     time.Time
	lastRateSweep time.Time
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

// deviceRateLimitBucketIP normalizes client IPs for rate limiting: IPv4 stays
// per-address while IPv6 addresses are bucketed to their /64 network prefix so
// rotating host bits inside a /64 allocation cannot bypass rate limits.
func deviceRateLimitBucketIP(rawIP string) string {
	s := strings.TrimSpace(rawIP)
	if s == "" {
		return "unknown"
	}
	if host, _, err := net.SplitHostPort(s); err == nil {
		s = host
	}
	s = strings.Trim(s, "[]")
	ip := net.ParseIP(s)
	if ip == nil {
		return "unknown"
	}
	if ip4 := ip.To4(); ip4 != nil {
		return ip4.String()
	}
	masked := ip.Mask(net.CIDRMask(64, 128))
	return masked.String() + "/64"
}

func (st *deviceAuthStore) allowRate(scope, rawIP string, limit int) bool {
	bucket := scope + ":" + deviceRateLimitBucketIP(rawIP)
	now := st.now()
	cutoff := now.Add(-deviceAuthRateWindow)

	st.mu.Lock()
	defer st.mu.Unlock()

	if len(st.rateByIP) >= deviceAuthMaxRateIPs || now.Sub(st.lastRateSweep) >= deviceAuthRateWindow {
		for k, times := range st.rateByIP {
			if len(times) == 0 || !times[len(times)-1].After(cutoff) {
				delete(st.rateByIP, k)
			}
		}
		st.lastRateSweep = now
	}

	hist, exists := st.rateByIP[bucket]
	if !exists && len(st.rateByIP) >= deviceAuthMaxRateIPs {
		// Fail closed when the bounded rate map is saturated with active buckets.
		return false
	}
	kept := hist[:0]
	for _, ts := range hist {
		if ts.After(cutoff) {
			kept = append(kept, ts)
		}
	}
	if len(kept) >= limit {
		st.rateByIP[bucket] = kept
		return false
	}
	st.rateByIP[bucket] = append(kept, now)
	return true
}

func (st *deviceAuthStore) allowStartIP(ip string) bool {
	return st.allowRate("start", ip, deviceAuthStartRateMax)
}

func (st *deviceAuthStore) allowPollIP(ip string) bool {
	return st.allowRate("poll", ip, deviceAuthPollRateMax)
}

func (st *deviceAuthStore) maybeSweepLocked(now time.Time, force bool) {
	if !force && now.Sub(st.lastSweep) < deviceAuthMemSweepInterval && len(st.byHash) < deviceAuthMaxPending {
		return
	}
	for h, rec := range st.byHash {
		if !now.Before(rec.ExpiresAt) {
			delete(st.byUser, normalizeUserCode(rec.UserCode))
			delete(st.byHash, h)
		}
	}
	st.lastSweep = now
}

func (st *deviceAuthStore) put(ctx context.Context, rec *deviceAuthRecord) error {
	now := st.now()
	ttl := rec.ExpiresAt.Sub(now)
	if ttl < time.Second {
		ttl = time.Second
	}
	if st.redis != nil && st.redis.Redis() != nil {
		raw, err := json.Marshal(rec)
		if err != nil {
			return err
		}
		keys := []string{
			st.prefix + "code:" + rec.DeviceHash,
			st.prefix + "user:" + normalizeUserCode(rec.UserCode),
			st.prefix + "pending",
		}
		res, err := deviceAuthPutScript.Run(
			ctx, st.redis.Redis(), keys,
			rec.DeviceHash, string(raw), ttl.Milliseconds(),
			now.Unix(), rec.ExpiresAt.Unix(), deviceAuthMaxPending,
		).Int()
		if err != nil {
			return err
		}
		if res == 0 {
			return models.ErrServiceUnavailable("too many pending device sign-in requests")
		}
		return nil
	}
	st.mu.Lock()
	defer st.mu.Unlock()
	st.maybeSweepLocked(now, len(st.byHash) >= deviceAuthMaxPending)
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
		rdb := st.redis.Redis()
		userKey := st.prefix + "user:" + norm
		pendingKey := st.prefix + "pending"
		for attempt := 0; attempt < deviceAuthCASMaxAttempts; attempt++ {
			hash, err := rdb.Get(ctx, userKey).Result()
			if err == redis.Nil {
				return nil, false, nil
			}
			if err != nil {
				return nil, false, err
			}
			codeKey := st.prefix + "code:" + hash
			raw, err := rdb.Get(ctx, codeKey).Bytes()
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
			swapped, err := deviceAuthUpdateCASScript.Run(
				ctx, rdb, []string{codeKey, userKey, pendingKey},
				string(raw), string(updated), ttl.Milliseconds(), hash,
			).Int()
			if err != nil {
				return nil, true, err
			}
			if swapped == 1 {
				return &rec, true, nil
			}
		}
		return nil, false, errors.New("device auth concurrent state conflict")
	}

	st.mu.Lock()
	defer st.mu.Unlock()
	st.maybeSweepLocked(now, false)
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
// Pending polls use CAS so they can never overwrite a concurrent approval/denial.
func (st *deviceAuthStore) poll(ctx context.Context, deviceCode string) (rec *deviceAuthRecord, slowDown bool, found bool, err error) {
	hash := hashDeviceCode(deviceCode)
	now := st.now()
	if st.redis != nil && st.redis.Redis() != nil {
		rdb := st.redis.Redis()
		codeKey := st.prefix + "code:" + hash
		pendingKey := st.prefix + "pending"
		for attempt := 0; attempt < deviceAuthCASMaxAttempts; attempt++ {
			raw, err := rdb.Get(ctx, codeKey).Bytes()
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
			userKey := st.prefix + "user:" + normalizeUserCode(r.UserCode)
			if !now.Before(r.ExpiresAt) {
				pipe := rdb.Pipeline()
				pipe.Del(ctx, codeKey, userKey)
				pipe.ZRem(ctx, pendingKey, hash)
				_, _ = pipe.Exec(ctx)
				return nil, false, false, nil
			}
			if r.Status == "approved" || r.Status == "denied" {
				consumed, err := deviceAuthConsumeCASScript.Run(
					ctx, rdb, []string{codeKey, userKey, pendingKey},
					string(raw), hash,
				).Int()
				if err != nil {
					return nil, false, false, err
				}
				if consumed == 1 {
					return &r, false, true, nil
				}
				continue
			}
			slow := false
			if !r.LastPollAt.IsZero() && now.Sub(r.LastPollAt) < time.Duration(r.IntervalSec)*time.Second {
				r.IntervalSec = deviceAuthSlowDownSec
				slow = true
			}
			r.LastPollAt = now
			updated, err := json.Marshal(&r)
			if err != nil {
				return nil, false, false, err
			}
			ttl := r.ExpiresAt.Sub(now)
			if ttl < time.Second {
				ttl = time.Second
			}
			swapped, err := deviceAuthPollPendingCASScript.Run(
				ctx, rdb, []string{codeKey},
				string(raw), string(updated), ttl.Milliseconds(),
			).Int()
			if err != nil {
				return nil, false, false, err
			}
			if swapped == 1 {
				return &r, slow, true, nil
			}
			// State changed concurrently (e.g. approved/denied during this poll); retry and observe it.
		}
		return nil, false, false, errors.New("device auth poll conflict")
	}

	st.mu.Lock()
	defer st.mu.Unlock()
	st.maybeSweepLocked(now, false)
	r, ok := st.byHash[hash]
	if !ok || !now.Before(r.ExpiresAt) {
		if ok {
			delete(st.byHash, hash)
			delete(st.byUser, normalizeUserCode(r.UserCode))
		}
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

// validatedDeviceVerificationURI gates RFC 8628 device auth fail-closed:
//   - OSS bundle auth MUST be active,
//   - TUI JWT signing secret MUST be configured (>= 16 bytes), AND
//   - AGENTCC_DEVICE_VERIFICATION_URI MUST be explicitly set to a valid HTTPS
//     URL (plain HTTP is allowed strictly for loopback localhost/127.0.0.1/::1
//     in local/test environments).
//
// It NEVER derives a verification URL from mcp.django.base_url (which is an
// internal cluster address in production Helm deployments).
func (s *Server) validatedDeviceVerificationURI() (string, bool) {
	if s == nil || s.cfg == nil || !s.cfg.OSSBundleActive() {
		return "", false
	}
	if len(s.tuiJWTSecret(s.cfg)) < 16 {
		return "", false
	}
	raw := strings.TrimSpace(os.Getenv("AGENTCC_DEVICE_VERIFICATION_URI"))
	if raw == "" {
		return "", false
	}
	u, err := url.Parse(raw)
	if err != nil || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return "", false
	}
	switch strings.ToLower(u.Scheme) {
	case "https":
		// Allowed for all hosts.
	case "http":
		h := strings.ToLower(u.Hostname())
		if h != "localhost" && h != "127.0.0.1" && h != "::1" {
			return "", false
		}
	default:
		return "", false
	}
	return strings.TrimRight(u.String(), "/"), true
}

func (s *Server) deviceAuthClusterReady() bool {
	if s == nil || s.cfg == nil || !s.cfg.Cluster.Enabled {
		return true
	}
	return s.stateRedisClient != nil && s.stateRedisClient.Redis() != nil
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
// Multi-replica deployments require shared Redis (enforced when cluster.enabled=true).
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
		verifyURI, ok := s.validatedDeviceVerificationURI()
		if !ok {
			models.WriteError(w, models.ErrNotFound("device_auth_disabled", "Device authorization login is not enabled on this gateway"))
			return
		}
		if !s.deviceAuthClusterReady() {
			models.WriteError(w, models.ErrServiceUnavailable("device authorization requires shared Redis in cluster mode"))
			return
		}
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
		if _, ok := s.validatedDeviceVerificationURI(); !ok {
			models.WriteError(w, models.ErrNotFound("device_auth_disabled", "Device authorization login is not enabled on this gateway"))
			return
		}
		if !s.deviceAuthClusterReady() {
			models.WriteError(w, models.ErrServiceUnavailable("device authorization requires shared Redis in cluster mode"))
			return
		}
		if !store.allowPollIP(middleware.ClientIP(r)) {
			w.Header().Set("Retry-After", "60")
			models.WriteError(w, &models.APIError{Status: http.StatusTooManyRequests, Type: models.ErrTypeRateLimit, Code: "rate_limited", Message: "too many device poll requests; please slow down", RetryAfter: "60"})
			return
		}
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
			if rec.TokenExpAt.IsZero() || !rec.TokenExpAt.After(now) {
				writeJSON(w, http.StatusGone, map[string]any{
					"status": "expired",
					"error":  "expired_token",
				})
				return
			}
			secret := s.tuiJWTSecret(s.cfg)
			if len(secret) < 16 {
				models.WriteError(w, models.ErrServiceUnavailable("TUI JWT signing secret is not configured"))
				return
			}
			// Fail closed if the family, seat, or org was revoked between approval and poll.
			subject, seatErr := bundleSeatSubject(rec.Org.ID, rec.User.ID)
			if revErr := checkTUISeatAndOrgRevocation(r.Context(), s.bundleQuota, s.bundleActive, BundleEntitlement{
				OrgID:         rec.Org.ID,
				UserID:        rec.User.ID,
				Subject:       subject,
				SeatMissing:   seatErr != nil,
				TokenFamilyID: rec.FamilyID,
			}); revErr != nil {
				if revErr.Status == http.StatusServiceUnavailable {
					models.WriteError(w, revErr)
					return
				}
				writeJSON(w, http.StatusForbidden, map[string]any{
					"status": "invalid",
					"error":  "access_denied",
				})
				return
			}
			tier := strings.TrimSpace(rec.BundleTier)
			if tier == "" {
				tier = "free"
			}
			fam := strings.TrimSpace(rec.FamilyID)
			if fam == "" {
				fam = "fam_" + ulid.Make().String()
			}
			claims := map[string]any{
				"sub":         rec.User.ID,
				"org_id":      rec.Org.ID,
				"user_id":     rec.User.ID,
				"bundle_tier": tier,
				"fam":         fam,
				"iat":         now.Unix(),
				"nbf":         now.Unix(),
				"exp":         rec.TokenExpAt.Unix(),
			}
			if bm := strings.TrimSpace(rec.BillingMode); bm != "" {
				claims["billing_mode"] = bm
			}
			if len(rec.Groups) > 0 {
				claims["groups"] = rec.Groups
			}
			if iss := strings.TrimSpace(os.Getenv("AGENTCC_TUI_JWT_ISSUER")); iss != "" {
				claims["iss"] = iss
			}
			// Mint the live HS256 TUI JWT only at poll time so no bearer secret
			// ever rests in Redis or memory between approval and consumption.
			accessToken, err := signHS256TUIJWT(secret, claims)
			if err != nil {
				models.WriteError(w, models.ErrInternal("failed to mint device session token"))
				return
			}
			expiresIn := int(rec.TokenExpAt.Sub(now).Seconds())
			if expiresIn < 0 {
				expiresIn = 0
			}
			resp := map[string]any{
				"status":       "approved",
				"accessToken":  accessToken,
				"access_token": accessToken,
				"tokenType":    "Bearer",
				"token_type":   "Bearer",
				"expiresIn":    expiresIn,
				"expires_in":   expiresIn,
				"user":         rec.User,
				"org":          rec.Org,
				"plan":         rec.Plan,
				"mcp":          s.callerMCPDiscovery(rec.Org.ID, rec.KeyID, rec.User.ID, rec.Groups, nil),
			}
			expStr := rec.TokenExpAt.UTC().Format(time.RFC3339)
			resp["expiresAt"] = expStr
			resp["expires_at"] = expStr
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
		if !s.deviceAuthClusterReady() {
			models.WriteError(w, models.ErrServiceUnavailable("device authorization requires shared Redis in cluster mode"))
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
		// Never accept caller-supplied access tokens; the gateway always mints
		// signed TUI JWTs from verified identity at poll time.
		if strings.TrimSpace(req.AccessToken) != "" {
			models.WriteError(w, models.ErrBadRequest("invalid_device_approval", "access_token must not be supplied; gateway mints session tokens on poll"))
			return
		}
		orgID := strings.TrimSpace(req.OrgID)
		userID := strings.TrimSpace(req.UserID)
		if normalizeUserCode(req.UserCode) == "" || !deviceOrgIDRE.MatchString(orgID) || !deviceUserIDRE.MatchString(userID) {
			models.WriteError(w, models.ErrBadRequest("invalid_device_approval", "valid user_code, org_id, and user_id are required"))
			return
		}
		if len(s.tuiJWTSecret(s.cfg)) < 16 {
			models.WriteError(w, models.ErrServiceUnavailable("TUI JWT signing secret is not configured"))
			return
		}

		// Resolve authoritative seat tier & billing mode from KeyStore when synced,
		// preventing approval callers from self-escalating tier/billing_mode.
		tier := strings.TrimSpace(req.BundleTier)
		billingMode := strings.TrimSpace(req.BillingMode)
		if s.keyStore != nil {
			if seatMD := s.keyStore.BundleSeatMetadata(orgID, userID); len(seatMD) > 0 {
				if storedTier := strings.TrimSpace(seatMD[metaBundleTier]); storedTier != "" {
					tier = storedTier
				}
				if storedBM, ok := keyscope.ParseBillingMode(seatMD); ok && storedBM.Valid() {
					billingMode = storedBM.String()
				}
			}
		}
		if tier == "" {
			tier = "free"
		}
		if strings.EqualFold(tier, "inactive") {
			models.WriteError(w, &models.APIError{
				Status:  http.StatusForbidden,
				Type:    models.ErrTypePermission,
				Code:    "bundle_seat_inactive",
				Message: "Model bundle seat is inactive or revoked",
			})
			return
		}
		if billingMode != "" {
			bm, ok := keyscope.ParseBillingMode(map[string]string{keyscope.MetaBillingMode: billingMode})
			if !ok || !bm.Valid() {
				models.WriteError(w, models.ErrBadRequest("invalid_device_approval", "invalid billing_mode"))
				return
			}
			billingMode = bm.String()
		}

		subject, seatErr := bundleSeatSubject(orgID, userID)
		if revErr := checkTUISeatAndOrgRevocation(r.Context(), s.bundleQuota, s.bundleActive, BundleEntitlement{
			OrgID:       orgID,
			UserID:      userID,
			Subject:     subject,
			SeatMissing: seatErr != nil,
		}); revErr != nil {
			models.WriteError(w, revErr)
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
		keyID := "tui_" + orgID + ":" + userID
		groups := sanitizeTUIGroups(req.Groups)
		familyID := "fam_" + ulid.Make().String()

		orgName := strings.TrimSpace(req.OrgName)
		if orgName == "" {
			orgName = orgID
		}
		plan := strings.TrimSpace(req.Plan)
		if plan == "" {
			plan = tier
		}
		_, found, err := store.updateByUserCode(r.Context(), req.UserCode, func(rec *deviceAuthRecord) error {
			rec.Status = "approved"
			rec.TokenExpAt = expAt
			rec.FamilyID = familyID
			rec.BundleTier = tier
			rec.BillingMode = billingMode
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
			"family_id":  familyID,
			"expires_at": expAt.UTC().Format(time.RFC3339),
		})
	}, admin)

	router.handleInspected("POST", "/-/auth/device/deny", "", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if !s.checkAdminAuth(w, r) {
			return
		}
		if !s.deviceAuthClusterReady() {
			models.WriteError(w, models.ErrServiceUnavailable("device authorization requires shared Redis in cluster mode"))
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
