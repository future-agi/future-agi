package accountpool

import (
	"encoding/json"
	"math"
	"net/http"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	baseCooldownDuration    = 15 * time.Second
	maxCooldownDuration     = 5 * time.Minute
	estCacheSavingsPerToken = 0.000002 // conservative ~$2.00 saved per 1M cached read tokens
)

type accountQuotaState struct {
	rpmRemaining             int64
	rpmLimit                 int64
	tpmRemaining             int64
	tpmLimit                 int64
	rpmResetAt               time.Time
	tpmResetAt               time.Time
	windows                  map[string]QuotaWindow
	representativeWindow     string
	planType                 string
	overageStatus            string
	usageSource              string
	usageSyncedAt            time.Time
	limitReset               *limitResetReading // nil when unknown; never changed in place
	dailyTokensUsed          int64
	dailyResetDay            string // YYYY-MM-DD (UTC)
	monthlyUSDUsed           float64
	monthlyResetMonth        string // YYYY-MM (UTC)
	cacheReadTokens          int64
	cacheWriteTokens         int64
	totalPromptTokens        int64
	estimatedCacheSavingsUSD float64
	reservedTokens           int64   // outstanding pre-dispatch reservations (local store only)
	reservedUSD              float64 // outstanding pre-dispatch reservations (local store only)
	cooldownUntil            time.Time
	cooldownReason           string
	consecutiveFailures      int // as shown: of the account and its models
	accountFailures          int // those that rested the whole account
	totalRequests            int64
	totalFailovers           int64
	lastStatusCode           int
	lastUpdatedAt            time.Time
	models                   map[string]*modelRest // by accountModelKey
}

// modelRest is the rest of one model on an account, after a rate limit on it.
type modelRest struct {
	until    time.Time
	failures int
}

// QuotaTracker tracks real-time upstream rate limits, daily/monthly soft caps,
// and automatic timed cooldowns across pooled accounts.
type QuotaTracker struct {
	mu           sync.RWMutex
	states       map[string]*accountQuotaState
	store        QuotaStore
	now          func() time.Time
	reservations map[string]*quotaReservation
	resvTTL      time.Duration
}

// SetStore attaches a durable/shared QuotaStore so daily token and monthly USD
// caps survive restarts and are shared across replicas.
func (q *QuotaTracker) SetStore(store QuotaStore) {
	q.mu.Lock()
	q.store = store
	q.mu.Unlock()
}

// NewQuotaTracker constructs a QuotaTracker using time.Now.
func NewQuotaTracker() *QuotaTracker {
	return &QuotaTracker{
		states:       make(map[string]*accountQuotaState),
		now:          time.Now,
		reservations: make(map[string]*quotaReservation),
	}
}

func (q *QuotaTracker) getOrCreateLocked(accountID string, now time.Time) *accountQuotaState {
	st, ok := q.states[accountID]
	if !ok {
		st = &accountQuotaState{
			dailyResetDay:     now.UTC().Format("2006-01-02"),
			monthlyResetMonth: now.UTC().Format("2006-01"),
			windows:           make(map[string]QuotaWindow),
		}
		q.states[accountID] = st
	}
	q.rolloverLocked(st, now)
	return st
}

func (q *QuotaTracker) rolloverLocked(st *accountQuotaState, now time.Time) {
	day := now.UTC().Format("2006-01-02")
	if st.dailyResetDay != day {
		st.dailyTokensUsed = 0
		st.dailyResetDay = day
	}
	month := now.UTC().Format("2006-01")
	if st.monthlyResetMonth != month {
		st.monthlyUSDUsed = 0
		st.monthlyResetMonth = month
	}
	// Auto-clear expired cooldown cleanly.
	if !st.cooldownUntil.IsZero() && !now.Before(st.cooldownUntil) {
		st.cooldownUntil = time.Time{}
		st.cooldownReason = ""
	}
	// Kept a while after the rest ends, so that the next failure rests longer.
	for key, rest := range st.models {
		if !now.Before(rest.until.Add(maxCooldownDuration)) {
			delete(st.models, key)
		}
	}
	// Reset rate-limit windows once their reset timestamp passes.
	if !st.rpmResetAt.IsZero() && !now.Before(st.rpmResetAt) {
		st.rpmRemaining = st.rpmLimit
		st.rpmResetAt = time.Time{}
	}
	if !st.tpmResetAt.IsZero() && !now.Before(st.tpmResetAt) {
		st.tpmRemaining = st.tpmLimit
		st.tpmResetAt = time.Time{}
	}
}

// ObserveResponse updates rate-limit headers, cooldown state, and request counters from an upstream response.
// A 429 rests only model, an accountModelKey of the account; with model "", or
// after another failure, the whole account rests.
func (q *QuotaTracker) ObserveResponse(accountID, model string, statusCode int, headers http.Header) {
	if accountID == "" {
		return
	}
	now := q.now()
	q.mu.Lock()
	defer q.mu.Unlock()

	st := q.getOrCreateLocked(accountID, now)
	st.totalRequests++
	st.lastStatusCode = statusCode
	st.lastUpdatedAt = now

	if headers != nil {
		parseRateLimitHeaders(st, headers, now)
	}

	if statusCode == http.StatusTooManyRequests && model != "" {
		st.consecutiveFailures++ // shown for the account, whatever rests
		rest := st.models[model]
		if rest == nil {
			rest = &modelRest{}
			if st.models == nil {
				st.models = make(map[string]*modelRest)
			}
			st.models[model] = rest
		}
		rest.failures++
		if until := now.Add(computeCooldownDuration(headers, st, now, rest.failures)); until.After(rest.until) {
			rest.until = until
		}
	} else if statusCode == http.StatusTooManyRequests || statusCode == 529 || (statusCode >= 500 && statusCode < 600) {
		st.consecutiveFailures++
		st.accountFailures++
		cd := computeCooldownDuration(headers, st, now, st.accountFailures)
		until := now.Add(cd)
		if until.After(st.cooldownUntil) {
			st.cooldownUntil = until
		}
		switch {
		case statusCode == http.StatusTooManyRequests:
			st.cooldownReason = "rate_limited_429"
		case statusCode == 529:
			st.cooldownReason = "provider_overloaded_529"
		case statusCode == http.StatusServiceUnavailable:
			st.cooldownReason = "service_unavailable_503"
		default:
			st.cooldownReason = "upstream_error_" + strconv.Itoa(statusCode)
		}
	} else if statusCode >= 200 && statusCode < 400 {
		delete(st.models, model)
		st.consecutiveFailures, st.accountFailures = 0, 0
		st.cooldownUntil = time.Time{}
		st.cooldownReason = ""
	}
}

// RecordUsage records token consumption and USD spend for soft-cap tracking.
func (q *QuotaTracker) RecordUsage(accountID string, tokens int64, usd float64) {
	if accountID == "" {
		return
	}
	now := q.now()
	q.mu.Lock()
	defer q.mu.Unlock()

	st := q.getOrCreateLocked(accountID, now)
	if tokens > 0 {
		st.dailyTokensUsed += tokens
	}
	if usd > 0 {
		st.monthlyUSDUsed += usd
	}
	if q.store != nil && (tokens > 0 || usd > 0) {
		if d, m, ok := q.store.IncrementQuotaUsage(accountID, st.dailyResetDay, st.monthlyResetMonth, tokens, usd); ok {
			st.dailyTokensUsed = d
			st.monthlyUSDUsed = m
		}
	}
	st.lastUpdatedAt = now
}

// RecordCacheUsage records prompt-cache read/write tokens and prompt totals for an account.
func (q *QuotaTracker) RecordCacheUsage(accountID string, usage CacheUsage) {
	if accountID == "" {
		return
	}
	now := q.now()
	q.mu.Lock()
	defer q.mu.Unlock()

	st := q.getOrCreateLocked(accountID, now)
	addedTokens := usage.TotalTokens
	if addedTokens <= 0 && usage.PromptTokens > 0 {
		addedTokens = usage.PromptTokens
	}
	if addedTokens > 0 {
		st.dailyTokensUsed += addedTokens
	}
	if usage.USDUsed > 0 {
		st.monthlyUSDUsed += usage.USDUsed
	}
	if q.store != nil && (addedTokens > 0 || usage.USDUsed > 0) {
		if d, m, ok := q.store.IncrementQuotaUsage(accountID, st.dailyResetDay, st.monthlyResetMonth, addedTokens, usage.USDUsed); ok {
			st.dailyTokensUsed = d
			st.monthlyUSDUsed = m
		}
	}
	if usage.CacheReadTokens > 0 {
		st.cacheReadTokens += usage.CacheReadTokens
		st.estimatedCacheSavingsUSD += float64(usage.CacheReadTokens) * estCacheSavingsPerToken
	}
	if usage.CacheWriteTokens > 0 {
		st.cacheWriteTokens += usage.CacheWriteTokens
	}
	promptToks := usage.PromptTokens
	if promptToks < usage.CacheReadTokens+usage.CacheWriteTokens {
		promptToks = usage.CacheReadTokens + usage.CacheWriteTokens
	}
	if promptToks > 0 {
		st.totalPromptTokens += promptToks
	}
	st.lastUpdatedAt = now
}

// ParseUpstreamCacheUsage extracts prompt-cache telemetry from OpenAI, Anthropic, or Gemini JSON responses.
func ParseUpstreamCacheUsage(payload []byte) CacheUsage {
	if len(payload) == 0 {
		return CacheUsage{}
	}
	var env struct {
		Usage *struct {
			PromptTokens             int64 `json:"prompt_tokens"`
			TotalTokens              int64 `json:"total_tokens"`
			InputTokens              int64 `json:"input_tokens"`
			OutputTokens             int64 `json:"output_tokens"`
			CacheReadInputTokens     int64 `json:"cache_read_input_tokens"`
			CacheCreationInputTokens int64 `json:"cache_creation_input_tokens"`
			PromptTokensDetails      *struct {
				CachedTokens int64 `json:"cached_tokens"`
			} `json:"prompt_tokens_details"`
		} `json:"usage"`
		UsageMetadata *struct {
			PromptTokenCount        int64 `json:"promptTokenCount"`
			CachedContentTokenCount int64 `json:"cachedContentTokenCount"`
			TotalTokenCount         int64 `json:"totalTokenCount"`
		} `json:"usageMetadata"`
	}
	if err := json.Unmarshal(payload, &env); err != nil {
		return CacheUsage{}
	}
	var out CacheUsage
	if u := env.Usage; u != nil {
		// OpenAI format
		if u.PromptTokens > 0 {
			out.PromptTokens = u.PromptTokens
		}
		if u.PromptTokensDetails != nil && u.PromptTokensDetails.CachedTokens > 0 {
			out.CacheReadTokens = u.PromptTokensDetails.CachedTokens
		}
		// Anthropic format
		if u.CacheReadInputTokens > 0 {
			out.CacheReadTokens = u.CacheReadInputTokens
		}
		if u.CacheCreationInputTokens > 0 {
			out.CacheWriteTokens = u.CacheCreationInputTokens
		}
		if out.PromptTokens == 0 && (u.InputTokens > 0 || u.CacheReadInputTokens > 0 || u.CacheCreationInputTokens > 0) {
			out.PromptTokens = u.InputTokens + u.CacheReadInputTokens + u.CacheCreationInputTokens
		}
		if u.TotalTokens > 0 {
			out.TotalTokens = u.TotalTokens
		} else if u.InputTokens+u.OutputTokens > 0 {
			out.TotalTokens = u.InputTokens + u.OutputTokens + u.CacheReadInputTokens + u.CacheCreationInputTokens
		}
	}
	if gm := env.UsageMetadata; gm != nil {
		if gm.PromptTokenCount > 0 {
			out.PromptTokens = gm.PromptTokenCount
		}
		if gm.CachedContentTokenCount > 0 {
			out.CacheReadTokens = gm.CachedContentTokenCount
		}
		if gm.TotalTokenCount > 0 {
			out.TotalTokens = gm.TotalTokenCount
		}
	}
	return out
}

// RecordFailover increments the failover counter for an account that was bypassed due to error/429.
func (q *QuotaTracker) RecordFailover(accountID string) {
	if accountID == "" {
		return
	}
	now := q.now()
	q.mu.Lock()
	defer q.mu.Unlock()
	st := q.getOrCreateLocked(accountID, now)
	st.totalFailovers++
}

// SetCooldown forces a manual or error-triggered cooldown on an account.
func (q *QuotaTracker) SetCooldown(accountID string, d time.Duration, reason string) {
	if accountID == "" || d <= 0 {
		return
	}
	now := q.now()
	q.mu.Lock()
	defer q.mu.Unlock()
	st := q.getOrCreateLocked(accountID, now)
	st.consecutiveFailures++
	st.accountFailures++
	st.cooldownUntil = now.Add(d)
	st.cooldownReason = reason
	st.lastUpdatedAt = now
}

// ClearRest ends every rest of an account and of its models, as after a reset
// of its limits.
func (q *QuotaTracker) ClearRest(accountID string) {
	q.mu.Lock()
	defer q.mu.Unlock()
	st, ok := q.states[accountID]
	if !ok {
		return
	}
	st.cooldownUntil, st.cooldownReason = time.Time{}, ""
	st.consecutiveFailures, st.accountFailures = 0, 0
	st.models = nil
}

// usageSyncedAt is when the usage of accountID was last read, zero for never.
func (q *QuotaTracker) usageSyncedAt(accountID string) time.Time {
	q.mu.RLock()
	defer q.mu.RUnlock()
	if st, ok := q.states[accountID]; ok {
		return st.usageSyncedAt
	}
	return time.Time{}
}

// Delete removes tracked state for a deleted account.
func (q *QuotaTracker) Delete(accountID string) {
	q.mu.Lock()
	defer q.mu.Unlock()
	delete(q.states, accountID)
	if q.store != nil {
		q.store.DeleteQuotaUsage(accountID)
	}
}

// RestUntil is when accountID can take a request for model again: the later end
// of the account's own rest and the model's. It is not in the future when
// neither rests.
func (q *QuotaTracker) RestUntil(accountID, model string) time.Time {
	q.mu.RLock()
	defer q.mu.RUnlock()
	st, ok := q.states[accountID]
	if !ok {
		return time.Time{}
	}
	until := st.cooldownUntil
	if rest := st.models[model]; rest != nil && rest.until.After(until) {
		until = rest.until
	}
	return until
}

// IsResting reports whether accountID or model on it rests.
func (q *QuotaTracker) IsResting(accountID, model string) bool {
	return q.now().Before(q.RestUntil(accountID, model))
}

// anyModelRests reports whether some model on accountID rests.
func (q *QuotaTracker) anyModelRests(accountID string) bool {
	now := q.now()
	q.mu.RLock()
	defer q.mu.RUnlock()
	if st, ok := q.states[accountID]; ok {
		for _, rest := range st.models {
			if now.Before(rest.until) {
				return true
			}
		}
	}
	return false
}

// IsCooling reports whether accountID as a whole is currently in an active cooldown window.
func (q *QuotaTracker) IsCooling(accountID string) bool {
	now := q.now()
	q.mu.RLock()
	st, ok := q.states[accountID]
	if !ok {
		q.mu.RUnlock()
		return false
	}
	cooling := !st.cooldownUntil.IsZero() && now.Before(st.cooldownUntil)
	q.mu.RUnlock()
	return cooling
}

// IsCapped reports whether the account has reached its daily token cap or monthly USD cap.
func (q *QuotaTracker) IsCapped(acct *Account) bool {
	if acct == nil || (acct.DailyTokenCap <= 0 && acct.MonthlyUSDCap <= 0) {
		return false
	}
	snap := q.Snapshot(acct)
	if acct.DailyTokenCap > 0 && snap.DailyTokensUsed >= acct.DailyTokenCap {
		return true
	}
	if acct.MonthlyUSDCap > 0 && snap.MonthlyUSDUsed >= acct.MonthlyUSDCap {
		return true
	}
	return false
}

// hold is what keeps acct from taking a request for model now: a cap it has
// reached (the daily token cap resets at the next UTC day, the monthly USD cap
// at the next UTC month), or else its own rest or the model's. A resting hold
// with no wait is an account that Reserve refused, though its cap is not
// reached here yet.
func (q *QuotaTracker) hold(acct *Account, model string) AccountHold {
	now := q.now().UTC()
	snap := q.Snapshot(acct)
	h := AccountHold{Reason: HoldResting, Provider: acct.Provider}
	if until := q.RestUntil(acct.ID, model); until.After(now) {
		h.Wait = until.Sub(now)
	}
	if snap.DailyTokenCap > 0 && snap.DailyTokensUsed >= snap.DailyTokenCap {
		h.Reason, h.Cap = HoldCapped, "daily token cap"
		h.ResetsAt = time.Date(now.Year(), now.Month(), now.Day()+1, 0, 0, 0, 0, time.UTC)
	}
	if snap.MonthlyUSDCap > 0 && snap.MonthlyUSDUsed >= snap.MonthlyUSDCap {
		h.Reason, h.Cap = HoldCapped, "monthly spend cap"
		h.ResetsAt = time.Date(now.Year(), now.Month()+1, 1, 0, 0, 0, 0, time.UTC)
	}
	if h.Reason == HoldCapped {
		h.Wait = h.ResetsAt.Sub(now)
	}
	return h
}

// Snapshot computes a live QuotaSnapshot for acct.
func (q *QuotaTracker) Snapshot(acct *Account) QuotaSnapshot {
	if acct == nil {
		return QuotaSnapshot{RPMRemainingPct: 100, TPMRemainingPct: 100, HeadroomPct: 100}
	}
	now := q.now()
	day := now.UTC().Format("2006-01-02")
	month := now.UTC().Format("2006-01")
	q.mu.RLock()
	st, ok := q.states[acct.ID]
	store := q.store
	var cp accountQuotaState
	var windows []QuotaWindow
	if ok {
		cp = *st
		// The struct copy still shares the live map, which every recorded answer
		// writes: read it before the lock is released.
		windows = cloneQuotaWindows(st.windows)
		cp.windows = nil
	}
	q.mu.RUnlock()

	limitReset := limitResetStatus(acct, cp.limitReset, cp.usageSyncedAt, windows, now)
	if !ok && store == nil {
		return QuotaSnapshot{
			LimitReset:      limitReset,
			RPMRemainingPct: 100,
			TPMRemainingPct: 100,
			HeadroomPct:     100,
			DailyTokenCap:   acct.DailyTokenCap,
			MonthlyUSDCap:   acct.MonthlyUSDCap,
		}
	}
	if cp.dailyResetDay != day {
		cp.dailyTokensUsed = 0
	}
	if cp.monthlyResetMonth != month {
		cp.monthlyUSDUsed = 0
	}
	if store != nil {
		if d, m, storeOK := store.GetQuotaUsage(acct.ID, day, month); storeOK {
			cp.dailyTokensUsed = d
			cp.monthlyUSDUsed = m
		}
	}
	if !cp.cooldownUntil.IsZero() && !now.Before(cp.cooldownUntil) {
		cp.cooldownUntil = time.Time{}
		cp.cooldownReason = ""
	}
	if !cp.rpmResetAt.IsZero() && !now.Before(cp.rpmResetAt) {
		cp.rpmRemaining = cp.rpmLimit
	}
	if !cp.tpmResetAt.IsZero() && !now.Before(cp.tpmResetAt) {
		cp.tpmRemaining = cp.tpmLimit
	}

	rpmPct := 100.0
	if cp.rpmLimit > 0 {
		rpmPct = clampPct(float64(cp.rpmRemaining) / float64(cp.rpmLimit) * 100.0)
	}
	tpmPct := 100.0
	if cp.tpmLimit > 0 {
		tpmPct = clampPct(float64(cp.tpmRemaining) / float64(cp.tpmLimit) * 100.0)
	}

	headroom := math.Min(rpmPct, tpmPct)
	if acct.DailyTokenCap > 0 {
		rem := float64(acct.DailyTokenCap-cp.dailyTokensUsed) / float64(acct.DailyTokenCap) * 100.0
		headroom = math.Min(headroom, clampPct(rem))
	}
	if acct.MonthlyUSDCap > 0 {
		rem := (acct.MonthlyUSDCap - cp.monthlyUSDUsed) / acct.MonthlyUSDCap * 100.0
		headroom = math.Min(headroom, clampPct(rem))
	}
	if !cp.cooldownUntil.IsZero() && now.Before(cp.cooldownUntil) {
		headroom = 0
	}

	cacheHitRate := 0.0
	if cp.totalPromptTokens > 0 && cp.cacheReadTokens > 0 {
		cacheHitRate = clampPct(float64(cp.cacheReadTokens) / float64(cp.totalPromptTokens) * 100.0)
	}
	utilization := clampPct(100.0 - headroom)

	dailyReset := time.Date(now.UTC().Year(), now.UTC().Month(), now.UTC().Day()+1, 0, 0, 0, 0, time.UTC)
	monthlyReset := time.Date(now.UTC().Year(), now.UTC().Month()+1, 1, 0, 0, 0, 0, time.UTC)
	snap := QuotaSnapshot{
		LimitReset:               limitReset,
		RepresentativeWindow:     cp.representativeWindow,
		PlanType:                 cp.planType,
		OverageStatus:            cp.overageStatus,
		UsageSource:              cp.usageSource,
		UsageSyncedAt:            timePtr(cp.usageSyncedAt),
		Windows:                  windows,
		RPMResetAt:               timePtr(cp.rpmResetAt),
		TPMResetAt:               timePtr(cp.tpmResetAt),
		DailyResetAt:             &dailyReset,
		MonthlyResetAt:           &monthlyReset,
		RPMRemaining:             cp.rpmRemaining,
		RPMLimit:                 cp.rpmLimit,
		TPMRemaining:             cp.tpmRemaining,
		TPMLimit:                 cp.tpmLimit,
		RPMRemainingPct:          round2(rpmPct),
		TPMRemainingPct:          round2(tpmPct),
		HeadroomPct:              round2(headroom),
		UtilizationPct:           round2(utilization),
		DailyTokensUsed:          cp.dailyTokensUsed,
		DailyTokenCap:            acct.DailyTokenCap,
		MonthlyUSDUsed:           round4(cp.monthlyUSDUsed),
		MonthlyUSDCap:            acct.MonthlyUSDCap,
		CacheReadTokens:          cp.cacheReadTokens,
		CacheWriteTokens:         cp.cacheWriteTokens,
		TotalPromptTokens:        cp.totalPromptTokens,
		CacheHitRatePct:          round2(cacheHitRate),
		EstimatedCacheSavingsUSD: round4(cp.estimatedCacheSavingsUSD),
		CooldownReason:           cp.cooldownReason,
		ConsecutiveFailures:      cp.consecutiveFailures,
		TotalRequests:            cp.totalRequests,
		TotalFailovers:           cp.totalFailovers,
		LastStatusCode:           cp.lastStatusCode,
	}
	if !cp.cooldownUntil.IsZero() {
		t := cp.cooldownUntil
		snap.CooldownUntil = &t
	}
	if !cp.lastUpdatedAt.IsZero() {
		t := cp.lastUpdatedAt
		snap.LastUpdatedAt = &t
	}
	return snap
}

func parseRateLimitHeaders(st *accountQuotaState, h http.Header, now time.Time) {
	if st.windows == nil {
		st.windows = make(map[string]QuotaWindow)
	}
	// OpenAI / standard x-ratelimit-* headers
	if v, ok := parseHeaderInt64(h, "x-ratelimit-limit-requests"); ok {
		st.rpmLimit = v
	}
	if v, ok := parseHeaderInt64(h, "x-ratelimit-remaining-requests"); ok {
		st.rpmRemaining = v
	}
	if v, ok := parseHeaderInt64(h, "x-ratelimit-limit-tokens"); ok {
		st.tpmLimit = v
	}
	if v, ok := parseHeaderInt64(h, "x-ratelimit-remaining-tokens"); ok {
		st.tpmRemaining = v
	}
	if t, ok := parseResetHeader(h.Get("x-ratelimit-reset-requests"), now); ok {
		st.rpmResetAt = t
	}
	if t, ok := parseResetHeader(h.Get("x-ratelimit-reset-tokens"), now); ok {
		st.tpmResetAt = t
	}

	for _, spec := range []struct {
		name, used, reset, resetAfter, limit, status, windowMin string
		defaultWindowSec                                        int64
		isFraction                                              bool
	}{
		{
			name: "5h", used: "anthropic-ratelimit-unified-5h-utilization",
			reset: "anthropic-ratelimit-unified-5h-reset", limit: "anthropic-ratelimit-unified-5h-limit",
			status: "anthropic-ratelimit-unified-5h-status", defaultWindowSec: 18000, isFraction: true,
		},
		{
			name: "7d", used: "anthropic-ratelimit-unified-7d-utilization",
			reset: "anthropic-ratelimit-unified-7d-reset", limit: "anthropic-ratelimit-unified-7d-limit",
			status: "anthropic-ratelimit-unified-7d-status", defaultWindowSec: 604800, isFraction: true,
		},
		{
			name: "primary", used: "x-codex-primary-used-percent",
			reset: "x-codex-primary-reset-at", resetAfter: "x-codex-primary-reset-after-seconds",
			limit: "x-codex-primary-limit", windowMin: "x-codex-primary-window-minutes", isFraction: false,
		},
		{
			name: "secondary", used: "x-codex-secondary-used-percent",
			reset: "x-codex-secondary-reset-at", resetAfter: "x-codex-secondary-reset-after-seconds",
			limit: "x-codex-secondary-limit", windowMin: "x-codex-secondary-window-minutes", isFraction: false,
		},
	} {
		w, held := st.windows[spec.name]
		w.UsageUnknown = w.UsageUnknown || !held
		updated := false
		if raw := strings.TrimSpace(h.Get(spec.used)); raw != "" {
			if pct, err := strconv.ParseFloat(strings.TrimSuffix(raw, "%"), 64); err == nil {
				if spec.isFraction && !strings.Contains(raw, "%") && pct <= 1.5 {
					pct *= 100
				}
				w.UsedPct = clampPct(pct)
				w.RemainingPct = round2(100 - clampPct(pct))
				w.UsageUnknown = false
				updated = true
			}
		}
		if spec.reset != "" {
			if t, ok := parseResetHeader(h.Get(spec.reset), now); ok {
				w.ResetsAt = &t
				if t.After(now) {
					w.ResetAfterSec = int64(t.Sub(now).Seconds())
				}
				updated = true
			}
		}
		if spec.resetAfter != "" {
			if secs, ok := parseHeaderInt64(h, spec.resetAfter); ok && secs >= 0 {
				w.ResetAfterSec = secs
				if w.ResetsAt == nil && secs > 0 {
					t := now.Add(time.Duration(secs) * time.Second)
					w.ResetsAt = &t
				}
				updated = true
			}
		}
		if spec.limit != "" {
			if lim := strings.TrimSpace(h.Get(spec.limit)); lim != "" {
				w.LimitName = lim
				updated = true
			}
		}
		if spec.status != "" {
			if status := strings.TrimSpace(h.Get(spec.status)); status != "" {
				w.Status = status
				updated = true
			}
		}
		if spec.windowMin != "" {
			if mins, ok := parseHeaderInt64(h, spec.windowMin); ok && mins > 0 {
				w.WindowSeconds = mins * 60
				updated = true
			}
		}
		if updated {
			w.Name = spec.name
			if w.WindowSeconds == 0 && spec.defaultWindowSec > 0 {
				w.WindowSeconds = spec.defaultWindowSec
			}
			st.windows[spec.name] = w
		}
	}
	if v := strings.TrimSpace(h.Get("anthropic-ratelimit-unified-representative-claim")); v != "" {
		st.representativeWindow = v
	}
	if v := strings.TrimSpace(h.Get("anthropic-ratelimit-unified-overage-status")); v != "" {
		st.overageStatus = v
	}
	if v := strings.TrimSpace(h.Get("x-codex-plan-type")); v != "" {
		st.planType = v
	}
	// Anthropic anthropic-ratelimit-* headers
	if v, ok := parseHeaderInt64(h, "anthropic-ratelimit-requests-limit"); ok {
		st.rpmLimit = v
	}
	if v, ok := parseHeaderInt64(h, "anthropic-ratelimit-requests-remaining"); ok {
		st.rpmRemaining = v
	}
	if v, ok := parseHeaderInt64(h, "anthropic-ratelimit-tokens-limit"); ok {
		st.tpmLimit = v
	}
	if v, ok := parseHeaderInt64(h, "anthropic-ratelimit-tokens-remaining"); ok {
		st.tpmRemaining = v
	}
	if t, ok := parseResetHeader(h.Get("anthropic-ratelimit-requests-reset"), now); ok {
		st.rpmResetAt = t
	}
	if t, ok := parseResetHeader(h.Get("anthropic-ratelimit-tokens-reset"), now); ok {
		st.tpmResetAt = t
	}
}

func computeCooldownDuration(h http.Header, st *accountQuotaState, now time.Time, failures int) time.Duration {
	if h != nil {
		if d, ok := parseRetryAfter(h.Get("retry-after"), now); ok && d > 0 {
			return minDuration(d, maxCooldownDuration)
		}
	}
	if !st.rpmResetAt.IsZero() && st.rpmResetAt.After(now) {
		return minDuration(st.rpmResetAt.Sub(now), maxCooldownDuration)
	}
	if !st.tpmResetAt.IsZero() && st.tpmResetAt.After(now) {
		return minDuration(st.tpmResetAt.Sub(now), maxCooldownDuration)
	}
	for _, w := range cloneQuotaWindows(st.windows) {
		if w.ResetsAt != nil && w.ResetsAt.After(now) {
			return minDuration(w.ResetsAt.Sub(now), maxCooldownDuration)
		}
		if w.ResetsAt == nil && w.ResetAfterSec > 0 {
			return minDuration(time.Duration(w.ResetAfterSec)*time.Second, maxCooldownDuration)
		}
	}
	if failures < 1 {
		failures = 1
	}
	shift := failures - 1
	if shift > 5 {
		shift = 5
	}
	d := baseCooldownDuration << shift
	return minDuration(d, maxCooldownDuration)
}

// UsageProbeUpdate carries parsed rate-limit windows and metadata returned by
// an active upstream usage probe so QuotaTracker can persist them across calls.
// Replicas share it as JSON.
type UsageProbeUpdate struct {
	Windows       []QuotaWindow      `json:"windows,omitempty"`
	PlanType      string             `json:"plan_type,omitempty"`
	OverageStatus string             `json:"overage_status,omitempty"`
	Source        string             `json:"source,omitempty"`
	SyncedAt      time.Time          `json:"synced_at"`
	LimitReset    *limitResetReading `json:"limit_reset,omitempty"`
}

// ApplyUsageProbe merges live usage probe windows and metadata into the
// account's quota state so subsequent GET /{id}/usage and snapshot reads
// reflect the refreshed values.
func (q *QuotaTracker) ApplyUsageProbe(accountID string, upd UsageProbeUpdate) {
	if accountID == "" {
		return
	}
	now := upd.SyncedAt.UTC()
	if now.IsZero() {
		now = q.now().UTC()
	}
	q.mu.Lock()
	defer q.mu.Unlock()
	st := q.getOrCreateLocked(accountID, now)
	if st.windows == nil {
		st.windows = make(map[string]QuotaWindow)
	}
	for _, w := range upd.Windows {
		if strings.TrimSpace(w.Name) == "" {
			continue
		}
		if held, ok := st.windows[w.Name]; ok && w.UsageUnknown && !held.UsageUnknown && held.ResetsAt != nil && held.ResetsAt.After(now) {
			// The window that is known still runs.
			w.UsedPct, w.RemainingPct, w.UsageUnknown = held.UsedPct, held.RemainingPct, false
		}
		st.windows[w.Name] = w
	}
	st.limitReset = upd.LimitReset
	if upd.PlanType != "" {
		st.planType = upd.PlanType
	}
	if upd.OverageStatus != "" {
		st.overageStatus = upd.OverageStatus
	}
	if upd.Source != "" {
		st.usageSource = upd.Source
	}
	st.usageSyncedAt = now
	st.lastUpdatedAt = now
}

func parseHeaderInt64(h http.Header, key string) (int64, bool) {
	raw := strings.TrimSpace(h.Get(key))
	if raw == "" {
		return 0, false
	}
	v, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || v < 0 {
		return 0, false
	}
	return v, true
}

func parseRetryAfter(raw string, now time.Time) (time.Duration, bool) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return 0, false
	}
	if secs, err := strconv.ParseFloat(s, 64); err == nil && secs > 0 {
		return time.Duration(secs * float64(time.Second)), true
	}
	if t, err := http.ParseTime(s); err == nil && t.After(now) {
		return t.Sub(now), true
	}
	return 0, false
}

func parseResetHeader(raw string, now time.Time) (time.Time, bool) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return time.Time{}, false
	}
	if t, err := time.Parse(time.RFC3339, s); err == nil {
		return t, true
	}
	if t, err := time.Parse(time.RFC3339Nano, s); err == nil {
		return t, true
	}
	if d, err := time.ParseDuration(s); err == nil && d > 0 {
		return now.Add(d), true
	}
	if secs, err := strconv.ParseInt(s, 10, 64); err == nil && secs > 0 {
		if secs > 1_000_000_000 {
			return time.Unix(secs, 0), true
		}
		return now.Add(time.Duration(secs) * time.Second), true
	}
	return time.Time{}, false
}

func clampPct(v float64) float64 {
	if v < 0 {
		return 0
	}
	if v > 100 {
		return 100
	}
	return v
}

func round2(v float64) float64 { return math.Round(v*100) / 100 }
func round4(v float64) float64 { return math.Round(v*10000) / 10000 }

func minDuration(a, b time.Duration) time.Duration {
	if a < b {
		return a
	}
	return b
}

func cloneQuotaWindows(in map[string]QuotaWindow) []QuotaWindow {
	if len(in) == 0 {
		return nil
	}
	out := make([]QuotaWindow, 0, len(in))
	for _, w := range in {
		out = append(out, w)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Name == out[j].Name {
			return out[i].WindowSeconds < out[j].WindowSeconds
		}
		return out[i].Name < out[j].Name
	})
	return out
}

func timePtr(t time.Time) *time.Time {
	if t.IsZero() {
		return nil
	}
	x := t
	return &x
}
