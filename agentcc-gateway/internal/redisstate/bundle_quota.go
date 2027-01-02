package redisstate

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unicode/utf8"

	"github.com/redis/go-redis/v9"
)

// Global kill-switch, dispute revocation, normalized shared pool, and slow-lane
// technical invariants. All global keys share the "{bundle_global}" hash tag so
// every Lua script executes strictly within ONE Redis Cluster hash slot (zero
// CROSSSLOT errors). Commercial campaign caps MUST be supplied explicitly via
// BundleQuotaConfig (zero defaults fail closed).
const (
	BundleGlobalHashTag                  = "{bundle_global}"
	PromoFreezeRedisKey                  = "{bundle_global}:freeze"
	BundleCampaignRedisKey               = "{bundle_global}:campaign:promo"
	BundleCampaignOverridesHashKey       = "{bundle_global}:campaign_overrides"
	MaxCampaignCapMicros           int64 = 10_000_000_000_000 // $10M safety ceiling
	BundleRevokedRedisHashKey            = "{bundle_global}:revoked"
	BundleRevokedVerRedisHashKey         = "{bundle_global}:revoked_ver"
	BundleRevokedTUIFamPrefix            = "{bundle_global}:revoked_tui_fam:"
	DefaultTUIFamilyRevokeTTL            = 20 * time.Minute // 1200s > 15m TUI JWT TTL
	MaxTUIFamilyRevokeTTL                = 24 * time.Hour
	PromoFreezeEnvVar                    = "FREEZE_OSS_BUNDLE_PROMO"
	BundlePoolFullUnits            int64 = 1_000_000_000 // 100.0000000% of one seat's shared OSS pool
	SlowLaneMaxConcurrent          int64 = 1
	SlowLaneMaxRPM                 int64 = 15
	SlowLaneMaxOutputTokens        int   = 2048
	BundleWindow5hMs               int64 = 5 * 60 * 60 * 1000
	BundleSlowRPMWindowMs          int64 = 60 * 1000
	DefaultBundleHoldTTL                 = 6 * time.Minute // >= max_request_timeout (5m) + 60s
	BundleTerminalTTL                    = 7 * 24 * time.Hour
	BundleTerminalTTLMs            int64 = int64(BundleTerminalTTL / time.Millisecond)
	bundleQuotaProbeTimeout              = 500 * time.Millisecond
	bundleOutboxMaxEntries               = 4096
	bundleOutboxMaxAttempts              = 8
)

// Canonical caller surfaces for per-surface usage accounting.
const (
	SurfaceOmegaTUI     = "omega_tui"
	SurfaceOmegaConsole = "omega_console"
	SurfaceOmegaEval    = "omega_eval"
	SurfaceAPI          = "api"
)

// NormalizeBundleSurface maps caller surface labels onto the 4 canonical
// surfaces so untrusted values cannot inject arbitrary Redis fields.
func NormalizeBundleSurface(raw string) string {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case SurfaceOmegaTUI, "tui":
		return SurfaceOmegaTUI
	case SurfaceOmegaConsole, "console":
		return SurfaceOmegaConsole
	case SurfaceOmegaEval, "eval", "evals":
		return SurfaceOmegaEval
	default:
		return SurfaceAPI
	}
}

// Deterministic funding source names in draw order.
const (
	FundingOSSBundle        = "oss_bundle"
	FundingAllModelsBundle  = "all_models_bundle"
	FundingPaidWallet       = "paid_wallet"
	FundingSlowLaneFallback = "slow_lane_fallback"
)

// Reserve outcome status codes.
const (
	BundleStatusOK                     = "ok"
	BundleStatusRevoked                = "bundle_revoked"
	BundleStatusPromoFrozen            = "promo_frozen"
	BundleStatusPromoExpired           = "promo_expired"
	BundleStatusCampaignCapExhausted   = "campaign_cap_exhausted"
	BundleStatusConcurrencyExceeded    = "concurrency_exceeded"
	BundleStatusWindow5hExhausted      = "window_5h_exhausted"
	BundleStatusWindowWeeklyExhausted  = "window_weekly_exhausted"
	BundleStatusDailyRequestsExhausted = "daily_requests_exhausted"
	BundleStatusMonthlyCapExhausted    = "monthly_cap_exhausted"
	BundleStatusWalletExhausted        = "wallet_exhausted"
	BundleStatusSlowLaneRateLimited    = "slow_lane_rate_limited"
	BundleStatusTerminal               = "terminal"
)

var (
	// ErrBundleQuotaUnavailable indicates durable Redis is unreachable, closed,
	// circuit-open, or failed to execute. Callers MUST fail closed with HTTP 503
	// and NEVER fall back to local replica counters or fail-open concurrency.
	ErrBundleQuotaUnavailable = errors.New("redisstate: bundle quota store unavailable (fail-closed)")
	// ErrBundleTerminalConflict is returned when Complete is called for an
	// already-completed nonce with conflicting settlement figures.
	ErrBundleTerminalConflict = errors.New("redisstate: conflicting terminal settlement for bundle nonce")
	// ErrInvalidBundleRequest is returned when a reserve/complete request has
	// malformed keys or negative/overflowing values.
	ErrInvalidBundleRequest = errors.New("redisstate: invalid bundle quota request")
)

// BundleQuotaConfig tunes global campaign caps on BundleQuotaStore.
// All campaign caps default to 0 (unconfigured) and fail closed unless
// supplied via deployment configuration or test fixtures.
type BundleQuotaConfig struct {
	PromoCapMicros      int64
	TasteCapMicros      int64
	TasteDailyCapMicros int64
	Now                 func() time.Time
}

// BundleOutboxStats reports bounded settlement retry outbox metrics.
type BundleOutboxStats struct {
	Enqueued  int64 `json:"enqueued"`
	Retried   int64 `json:"retried"`
	Succeeded int64 `json:"succeeded"`
	Failed    int64 `json:"failed"`
	Dropped   int64 `json:"dropped"`
	Pending   int64 `json:"pending"`
}

type bundleOutboxOpKind int

const (
	bundleOutboxComplete bundleOutboxOpKind = iota
	bundleOutboxGlobalComplete
	bundleOutboxGlobalCancel
)

type bundleOutboxItem struct {
	kind     bundleOutboxOpKind
	complete BundleCompleteRequest
	nonce    string
	actual   int64
	voidReq  bool
	attempts int
	nextAt   time.Time
}

// BundleQuotaStore is the fail-closed atomic Redis Lua admission & settlement
// ledger for config-driven model bundles. It executes strictly single-slot Lua
// scripts ({bundle_global} step followed by {<subject>} step, with automatic
// global rollback) so it is 100% Redis Cluster CROSSSLOT-safe.
type BundleQuotaStore struct {
	client           *Client
	prefix           string
	promoCapMicros   int64
	tasteCapMicros   int64
	tasteDailyMicros int64
	now              func() time.Time
	hasCustomNow     bool

	outboxMu      sync.Mutex
	outbox        []bundleOutboxItem
	outboxCap     int
	outboxWake    chan struct{}
	outboxStop    chan struct{}
	outboxOnce    sync.Once
	outboxStarted atomic.Bool
	outboxEnq     atomic.Int64
	outboxRetried atomic.Int64
	outboxSucc    atomic.Int64
	outboxFail    atomic.Int64
	outboxDrop    atomic.Int64
}

// NewBundleQuotaStore builds a fail-closed BundleQuotaStore over client.
// A nil client is never available: every operation returns ErrBundleQuotaUnavailable.
func NewBundleQuotaStore(client *Client, prefix string, cfg ...BundleQuotaConfig) *BundleQuotaStore {
	s := &BundleQuotaStore{
		client:     client,
		prefix:     prefix,
		now:        time.Now,
		outboxCap:  bundleOutboxMaxEntries,
		outboxWake: make(chan struct{}, 1),
		outboxStop: make(chan struct{}),
	}
	if len(cfg) > 0 {
		c := cfg[0]
		if c.PromoCapMicros > 0 {
			s.promoCapMicros = c.PromoCapMicros
		}
		if c.TasteCapMicros > 0 {
			s.tasteCapMicros = c.TasteCapMicros
		}
		if c.TasteDailyCapMicros > 0 {
			s.tasteDailyMicros = c.TasteDailyCapMicros
		}
		if c.Now != nil {
			s.now = c.Now
			s.hasCustomNow = true
		}
	}
	return s
}

// Close stops the background settlement retry outbox worker if started.
func (s *BundleQuotaStore) Close() {
	if s == nil {
		return
	}
	s.outboxOnce.Do(func() {
		close(s.outboxStop)
	})
}

func (s *BundleQuotaStore) ensureOutboxWorker() {
	if s == nil || !s.outboxStarted.CompareAndSwap(false, true) {
		return
	}
	go s.runOutboxLoop()
}

func (s *BundleQuotaStore) runOutboxLoop() {
	ticker := time.NewTicker(500 * time.Millisecond)
	defer ticker.Stop()
	for {
		select {
		case <-s.outboxStop:
			return
		case <-s.outboxWake:
			_ = s.DrainOutbox(context.Background())
		case <-ticker.C:
			_ = s.DrainOutbox(context.Background())
		}
	}
}

// EnqueueSettlementRetry records a failed Complete/Cancel settlement into the
// bounded retry outbox and logs a structured error. Never silently drops errors.
func (s *BundleQuotaStore) EnqueueSettlementRetry(req BundleCompleteRequest, cause error) {
	if s == nil {
		return
	}
	slog.Error("bundle quota settlement failed; enqueuing into bounded retry outbox",
		"subject", req.Subject,
		"nonce", req.Nonce,
		"void_request", req.VoidRequestCount,
		"actual_pool_units", req.ActualPoolUnits,
		"actual_bundle_micros", req.ActualBundleMicros,
		"actual_campaign_micros", req.ActualCampaignMicros,
		"error", cause,
	)
	s.enqueueOutboxItem(bundleOutboxItem{
		kind:     bundleOutboxComplete,
		complete: req,
		nextAt:   time.Now().Add(200 * time.Millisecond),
	})
}

func (s *BundleQuotaStore) enqueueGlobalCompleteRetry(nonce string, actualCampaign int64, voidReq bool, cause error) {
	if s == nil || nonce == "" {
		return
	}
	slog.Error("bundle global campaign settlement failed; enqueuing into bounded retry outbox",
		"nonce", nonce,
		"actual_campaign_micros", actualCampaign,
		"void_request", voidReq,
		"error", cause,
	)
	s.enqueueOutboxItem(bundleOutboxItem{
		kind:    bundleOutboxGlobalComplete,
		nonce:   nonce,
		actual:  actualCampaign,
		voidReq: voidReq,
		nextAt:  time.Now().Add(200 * time.Millisecond),
	})
}

func (s *BundleQuotaStore) enqueueGlobalCancelRetry(nonce string, cause error) {
	if s == nil || nonce == "" {
		return
	}
	slog.Error("bundle global campaign rollback failed; enqueuing into bounded retry outbox",
		"nonce", nonce,
		"error", cause,
	)
	s.enqueueOutboxItem(bundleOutboxItem{
		kind:   bundleOutboxGlobalCancel,
		nonce:  nonce,
		nextAt: time.Now().Add(200 * time.Millisecond),
	})
}

func (s *BundleQuotaStore) enqueueOutboxItem(item bundleOutboxItem) {
	if s == nil {
		return
	}
	s.ensureOutboxWorker()
	s.outboxMu.Lock()
	if s.outboxCap <= 0 {
		s.outboxCap = bundleOutboxMaxEntries
	}
	if len(s.outbox) >= s.outboxCap {
		s.outboxDrop.Add(1)
		s.outboxMu.Unlock()
		slog.Error("bundle settlement retry outbox full; dropping oldest/new entry",
			"capacity", s.outboxCap,
			"dropped_total", s.outboxDrop.Load(),
		)
		return
	}
	s.outbox = append(s.outbox, item)
	s.outboxEnq.Add(1)
	s.outboxMu.Unlock()
	select {
	case s.outboxWake <- struct{}{}:
	default:
	}
}

// OutboxStats returns current bounded settlement retry outbox counters.
func (s *BundleQuotaStore) OutboxStats() BundleOutboxStats {
	if s == nil {
		return BundleOutboxStats{}
	}
	s.outboxMu.Lock()
	pending := int64(len(s.outbox))
	s.outboxMu.Unlock()
	return BundleOutboxStats{
		Enqueued:  s.outboxEnq.Load(),
		Retried:   s.outboxRetried.Load(),
		Succeeded: s.outboxSucc.Load(),
		Failed:    s.outboxFail.Load(),
		Dropped:   s.outboxDrop.Load(),
		Pending:   pending,
	}
}

// DrainOutbox attempts one immediate retry pass over due entries in the bounded
// settlement retry outbox (also callable synchronously in tests). Returns the
// number of remaining pending entries.
func (s *BundleQuotaStore) DrainOutbox(ctx context.Context) int {
	if s == nil {
		return 0
	}
	if ctx == nil {
		ctx = context.Background()
	}
	now := time.Now()
	s.outboxMu.Lock()
	if len(s.outbox) == 0 {
		s.outboxMu.Unlock()
		return 0
	}
	batch := make([]bundleOutboxItem, 0, len(s.outbox))
	deferred := make([]bundleOutboxItem, 0)
	for _, it := range s.outbox {
		if !it.nextAt.IsZero() && now.Before(it.nextAt) {
			deferred = append(deferred, it)
			continue
		}
		batch = append(batch, it)
	}
	s.outbox = deferred
	s.outboxMu.Unlock()

	var requeue []bundleOutboxItem
	for _, it := range batch {
		s.outboxRetried.Add(1)
		var err error
		switch it.kind {
		case bundleOutboxComplete:
			_, err = s.Complete(ctx, it.complete)
			// Unknown reservation after TTL sweep or conflicting terminal is terminal.
			if errors.Is(err, ErrInvalidBundleRequest) || errors.Is(err, ErrBundleTerminalConflict) {
				err = nil
			}
		case bundleOutboxGlobalComplete:
			err = s.globalComplete(ctx, it.nonce, it.actual, it.voidReq)
			if errors.Is(err, ErrInvalidBundleRequest) || errors.Is(err, ErrBundleTerminalConflict) {
				err = nil
			}
		case bundleOutboxGlobalCancel:
			err = s.globalComplete(ctx, it.nonce, 0, true)
			if errors.Is(err, ErrInvalidBundleRequest) || errors.Is(err, ErrBundleTerminalConflict) {
				err = nil
			}
		}
		if err == nil {
			s.outboxSucc.Add(1)
			continue
		}
		it.attempts++
		if it.attempts >= bundleOutboxMaxAttempts {
			s.outboxFail.Add(1)
			slog.Error("bundle settlement outbox exhausted retries",
				"kind", it.kind,
				"nonce", it.nonce,
				"complete_nonce", it.complete.Nonce,
				"attempts", it.attempts,
				"error", err,
			)
			continue
		}
		backoff := time.Duration(1<<min(it.attempts, 5)) * 250 * time.Millisecond
		it.nextAt = time.Now().Add(backoff)
		requeue = append(requeue, it)
	}

	s.outboxMu.Lock()
	for _, it := range requeue {
		if len(s.outbox) < s.outboxCap {
			s.outbox = append(s.outbox, it)
		} else {
			s.outboxDrop.Add(1)
		}
	}
	remaining := len(s.outbox)
	s.outboxMu.Unlock()
	return remaining
}

// DrainOutboxForceNow ignores backoff timers and immediately retries every
// pending outbox item once (for deterministic recovery & unit tests).
func (s *BundleQuotaStore) DrainOutboxForceNow(ctx context.Context) int {
	if s == nil {
		return 0
	}
	s.outboxMu.Lock()
	for i := range s.outbox {
		s.outbox[i].nextAt = time.Time{}
	}
	s.outboxMu.Unlock()
	return s.DrainOutbox(ctx)
}

// Now returns the store's current UTC timestamp (respecting any injected test clock).
func (s *BundleQuotaStore) Now() time.Time {
	if s == nil || s.now == nil {
		return time.Now().UTC()
	}
	return s.now().UTC()
}

// ServerTime returns authoritative UTC time from Redis TIME (avoiding replica
// clock skew at month/week/day boundaries), honoring any injected test clock.
func (s *BundleQuotaStore) ServerTime(ctx context.Context) time.Time {
	if s == nil {
		return time.Now().UTC()
	}
	if s.hasCustomNow && s.now != nil {
		return s.now().UTC()
	}
	var serverNow time.Time
	err := s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		t, e := rdb.Time(opCtx).Result()
		if e == nil {
			serverNow = t.UTC()
		}
		return e
	})
	if err == nil && !serverNow.IsZero() {
		return serverNow
	}
	return s.Now()
}

// Ready reports whether the durable bundle quota Redis store can answer right
// now: client open, circuit breaker closed, bounded PING succeeds.
func (s *BundleQuotaStore) Ready(ctx context.Context) error {
	if s == nil || s.client == nil || s.client.closed.Load() {
		return ErrBundleQuotaUnavailable
	}
	if s.client.breaker.open() {
		return ErrBundleQuotaUnavailable
	}
	if ctx == nil {
		ctx = context.Background()
	}
	probeCtx, cancel := context.WithTimeout(ctx, bundleQuotaProbeTimeout)
	defer cancel()
	if err := s.client.Ready(probeCtx); err != nil {
		return fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	return nil
}

func (s *BundleQuotaStore) run(ctx context.Context, fn func(ctx context.Context, rdb redis.UniversalClient) error) error {
	if s == nil || s.client == nil || s.client.closed.Load() || !s.client.Available() {
		return ErrBundleQuotaUnavailable
	}
	if ctx == nil {
		ctx = context.Background()
	}
	// Run with WithoutCancel so mid-stream disconnect settlements still commit,
	// while enforcing a strict bounded timeout so outages fail closed promptly.
	opCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), managedOpTimeout)
	defer cancel()
	return s.client.Do(func(rdb redis.UniversalClient) error { return fn(opCtx, rdb) })
}

// globalKeys returns ONLY keys sharing the "{bundle_global}" Redis Cluster hash
// tag (Slot 1). ZERO per-seat keys appear in any global Lua script.
func (s *BundleQuotaStore) globalKeys() []string {
	return []string{
		s.prefix + PromoFreezeRedisKey,          // KEYS[1] {bundle_global}:freeze
		s.prefix + BundleCampaignRedisKey,       // KEYS[2] {bundle_global}:campaign:promo
		s.prefix + BundleRevokedRedisHashKey,    // KEYS[3] {bundle_global}:revoked (Hash)
		s.prefix + "{bundle_global}:holds",      // KEYS[4] active global campaign holds
		s.prefix + "{bundle_global}:holdexp",    // KEYS[5] global hold expiry ZSET
		s.prefix + "{bundle_global}:terminal",   // KEYS[6] idempotent global terminal markers
		s.prefix + "{bundle_global}:termexp",    // KEYS[7] 7d global terminal compaction ZSET
		s.prefix + BundleRevokedVerRedisHashKey, // KEYS[8] monotonic revocation version hash
		s.campaignOverridesKey(),                // KEYS[9] dynamic campaign cap & expiry overrides
	}
}

func (s *BundleQuotaStore) campaignOverridesKey() string {
	return s.prefix + BundleCampaignOverridesHashKey
}

// seatKeys returns ONLY keys sharing the "{<subject>}" Redis Cluster hash tag
// (Slot 2). ZERO global keys appear in any per-seat Lua script.
func (s *BundleQuotaStore) seatKeys(subject string) ([]string, error) {
	if validOrg(subject) != nil {
		return nil, ErrInvalidBundleRequest
	}
	base := s.prefix + "bundle:{" + subject + "}:"
	return []string{
		base + "state",        // KEYS[1] subject counters & wallet
		base + "holds",        // KEYS[2] active pre-flight holds
		base + "holdexp",      // KEYS[3] active hold expiry ZSET
		base + "terminal",     // KEYS[4] idempotent terminal markers
		base + "conc:primary", // KEYS[5] strict primary concurrency ZSET
		base + "win5h_idx",    // KEYS[6] rolling 5h index ZSET
		base + "win5h_rec",    // KEYS[7] rolling 5h per-nonce records
		base + "slow_rpm",     // KEYS[8] slow-lane 15 RPM ZSET
		base + "conc:slow",    // KEYS[9] slow-lane 1 conc ZSET
		base + "termexp",      // KEYS[10] 7d terminal marker compaction ZSET
	}, nil
}

// SetBundleRevoked revokes or restores a seat ("org:user") or org ("org") in
// the global {bundle_global}:revoked Hash (pushed by Django/Stripe via
// POST /-/bundle/revoke). Delegates to SetBundleRevokedVersioned with
// updatedAtMs == 0 for backwards compatibility.
func (s *BundleQuotaStore) SetBundleRevoked(ctx context.Context, orgOrSubject string, revoked bool, reason string) error {
	_, err := s.SetBundleRevokedVersioned(ctx, orgOrSubject, revoked, reason, 0)
	return err
}

// SetBundleRevokedVersioned atomically applies a revocation or restoration
// with monotonic version CAS on {bundle_global}:revoked_ver.
//   - When updatedAtMs == 0, applies unconditionally (backwards-compatible).
//   - When updatedAtMs > 0, ignores strictly older writes (< curVer); on equal
//     version (updatedAtMs == curVer), tie-breaks fail-closed to revoked=true.
func (s *BundleQuotaStore) SetBundleRevokedVersioned(ctx context.Context, orgOrSubject string, revoked bool, reason string, updatedAtMs int64) (bool, error) {
	if validOrg(orgOrSubject) != nil || updatedAtMs < 0 {
		return false, ErrInvalidBundleRequest
	}
	revFlag := 0
	if revoked {
		revFlag = 1
	}
	val := strings.TrimSpace(reason)
	if val == "" {
		val = "revoked"
	}
	var out []any
	err := s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		var e error
		out, e = bundleGlobalSetRevokedScript.Run(opCtx, rdb, s.globalKeys(),
			orgOrSubject, revFlag, val, updatedAtMs).Slice()
		return e
	})
	if err != nil {
		return false, fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	if len(out) < 1 {
		return false, fmt.Errorf("%w: invalid revoke CAS reply", ErrBundleQuotaUnavailable)
	}
	return asInt(out[0]) == 1, nil
}

// RevokeBundle marks an org or subject revoked in {bundle_global}:revoked.
func (s *BundleQuotaStore) RevokeBundle(ctx context.Context, orgOrSubject, reason string) error {
	return s.SetBundleRevoked(ctx, orgOrSubject, true, reason)
}

// IsBundleRevoked checks whether orgOrSubject is revoked in {bundle_global}:revoked
// (fails closed on Redis error).
func (s *BundleQuotaStore) IsBundleRevoked(ctx context.Context, orgOrSubject string) (bool, error) {
	if validOrg(orgOrSubject) != nil {
		return true, ErrInvalidBundleRequest
	}
	var val string
	err := s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		v, err := rdb.HGet(opCtx, s.prefix+BundleRevokedRedisHashKey, orgOrSubject).Result()
		if errors.Is(err, redis.Nil) {
			val = ""
			return nil
		}
		val = v
		return err
	})
	if err != nil {
		return true, fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	return isTruthyFreezeValue(val), nil
}

func validTUIFamilyID(familyID string) error {
	f := strings.TrimSpace(familyID)
	if f == "" || len(f) > 256 || f != familyID {
		return ErrInvalidBundleRequest
	}
	if strings.ContainsAny(f, " \t\r\n{}") {
		return ErrInvalidBundleRequest
	}
	return nil
}

// SetTUIFamilyRevoked immediately revokes (with TTL) or restores a TUI JWT
// token family ("fam" claim) in Redis under {bundle_global}:revoked_tui_fam:<fam>.
func (s *BundleQuotaStore) SetTUIFamilyRevoked(ctx context.Context, familyID string, revoked bool, ttl time.Duration, reason string) error {
	if validTUIFamilyID(familyID) != nil {
		return ErrInvalidBundleRequest
	}
	key := s.prefix + BundleRevokedTUIFamPrefix + familyID
	err := s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		if !revoked {
			return rdb.Del(opCtx, key).Err()
		}
		effectiveTTL := ttl
		if effectiveTTL <= 0 {
			effectiveTTL = DefaultTUIFamilyRevokeTTL
		}
		if effectiveTTL > MaxTUIFamilyRevokeTTL {
			effectiveTTL = MaxTUIFamilyRevokeTTL
		}
		val := strings.TrimSpace(reason)
		if val == "" {
			val = "revoked"
		}
		return rdb.Set(opCtx, key, val, effectiveTTL).Err()
	})
	if err != nil {
		return fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	return nil
}

// IsTUIFamilyRevoked reports whether the given TUI JWT token family ID ("fam")
// has been revoked in Redis. Always fails closed (returns true + ErrBundleQuotaUnavailable)
// if Redis is unreachable or returns an error.
func (s *BundleQuotaStore) IsTUIFamilyRevoked(ctx context.Context, familyID string) (bool, error) {
	if validTUIFamilyID(familyID) != nil {
		return true, ErrInvalidBundleRequest
	}
	key := s.prefix + BundleRevokedTUIFamPrefix + familyID
	var exists int64
	err := s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		n, err := rdb.Exists(opCtx, key).Result()
		exists = n
		return err
	})
	if err != nil {
		return true, fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	return exists > 0, nil
}

// AcquireStrict takes a strictly fail-closed concurrency lease in Redis with TTL
// using Redis server TIME. Never falls back to local memory or fails open.
func (s *BundleQuotaStore) AcquireStrict(ctx context.Context, scope, leaseID string, limit int64, ttl time.Duration) (bool, error) {
	if validOrg(scope) != nil || leaseID == "" || limit <= 0 || ttl <= 0 {
		return false, ErrInvalidBundleRequest
	}
	var granted int64
	err := s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		n, err := bundleStrictLeaseScript.Run(opCtx, rdb, []string{s.prefix + "bundle:{" + scope + "}:strict_conc"},
			limit, leaseID, ttl.Milliseconds()).Int64()
		granted = n
		return err
	})
	if err != nil {
		return false, fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	return granted == 1, nil
}

// ReleaseStrict releases a strict concurrency lease in Redis.
func (s *BundleQuotaStore) ReleaseStrict(ctx context.Context, scope, leaseID string) error {
	if validOrg(scope) != nil || leaseID == "" {
		return ErrInvalidBundleRequest
	}
	err := s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		return rdb.ZRem(opCtx, s.prefix+"bundle:{"+scope+"}:strict_conc", leaseID).Err()
	})
	if err != nil {
		return fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	return nil
}

// SetPromoFreeze sets or clears the global {bundle_global}:freeze kill-switch.
func (s *BundleQuotaStore) SetPromoFreeze(ctx context.Context, frozen bool, reason string) error {
	key := s.prefix + PromoFreezeRedisKey
	err := s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		if !frozen {
			return rdb.Del(opCtx, key).Err()
		}
		val := strings.TrimSpace(reason)
		if val == "" {
			val = "1"
		}
		return rdb.Set(opCtx, key, val, 0).Err()
	})
	if err != nil {
		return fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	return nil
}

// IsPromoFrozen reports whether either FREEZE_OSS_BUNDLE_PROMO env var or
// {bundle_global}:freeze is active. Fails closed if Redis is unreachable.
func (s *BundleQuotaStore) IsPromoFrozen(ctx context.Context) (bool, error) {
	if promoEnvFrozen() {
		return true, nil
	}
	key := s.prefix + PromoFreezeRedisKey
	var val string
	err := s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		v, err := rdb.Get(opCtx, key).Result()
		if errors.Is(err, redis.Nil) {
			val = ""
			return nil
		}
		val = v
		return err
	})
	if err != nil {
		return true, fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	return isTruthyFreezeValue(val), nil
}

func promoEnvFrozen() bool {
	return isTruthyFreezeValue(os.Getenv(PromoFreezeEnvVar))
}

func isTruthyFreezeValue(v string) bool {
	switch strings.ToLower(strings.TrimSpace(v)) {
	case "", "0", "false", "off", "no":
		return false
	default:
		return true
	}
}

// SeedWalletBalance sets a subject's non-negative paid wallet balance in micros.
func (s *BundleQuotaStore) SeedWalletBalance(ctx context.Context, subject string, balanceMicros int64) error {
	if balanceMicros < 0 {
		return ErrInvalidBundleRequest
	}
	keys, err := s.seatKeys(subject)
	if err != nil {
		return err
	}
	err = s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		return rdb.HSet(opCtx, keys[0], "wallet_balance", strconv.FormatInt(balanceMicros, 10)).Err()
	})
	if err != nil {
		return fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	return nil
}

// GetWalletBalance reads a subject's current paid wallet balance in micros.
func (s *BundleQuotaStore) GetWalletBalance(ctx context.Context, subject string) (int64, error) {
	keys, err := s.seatKeys(subject)
	if err != nil {
		return 0, err
	}
	var raw string
	err = s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		v, err := rdb.HGet(opCtx, keys[0], "wallet_balance").Result()
		if errors.Is(err, redis.Nil) {
			raw = "0"
			return nil
		}
		raw = v
		return err
	})
	if err != nil {
		return 0, fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	n, err := strconv.ParseInt(raw, 10, 64)
	if err != nil {
		return 0, fmt.Errorf("%w: malformed wallet balance", ErrBundleQuotaUnavailable)
	}
	return n, nil
}

func defaultPeriodKey(now time.Time, isPromo bool) string {
	u := now.UTC()
	epoch := "paid"
	if isPromo {
		epoch = "promo"
	}
	return fmt.Sprintf("%04d-%02d:%s", u.Year(), u.Month(), epoch)
}

// BundleReserveRequest defines one atomic pre-flight reservation request.
type BundleReserveRequest struct {
	Subject            string // per-seat key: "org_id:user_id"
	OrgID              string // org_id for org-wide dispute/refund revocation check
	Nonce              string
	Model              string
	Surface            string // canonical surface: omega_tui, omega_console, omega_eval, api
	PeriodKey          string // monthly period & epoch scope: "<YYYY-MM>:<promo|paid>"
	WeekKey            string // non-carryover tranche key or ISO week key
	DayKey             string // UTC YYYY-MM-DD
	IsPromo            bool   // promotional bundle grant subject to global promo campaign cap & expiry
	PromoExpiresAtUnix int64  // Unix seconds when promo grant expires (enforced via Redis TIME)
	IsTaste            bool   // request-capped taste tier subject to global taste campaign caps

	// Lane 1: oss_bundle (Vercel-style ONE shared normalized weighted pool per seat)
	TryOSSBundle          bool
	OSSPoolHoldUnits      int64 // normalized shared-pool units (100% = BundlePoolFullUnits = 1e9)
	OSSBundleHold         int64 // weighted USD micros (for per-model telemetry)
	CampaignHold          int64 // unweighted wholesale USD micros (for global campaign caps & weekly COGS cap)
	OSSConcLimit          int64
	OSSPoolMonthlyCap     int64 // normalized pool cap (typically BundlePoolFullUnits = 1e9)
	OSSPoolWeeklyCap      int64 // normalized weekly pool cap (e.g. 500_000_000 for 50%)
	OSSPoolWin5hCap       int64 // normalized 5h pool cap (e.g. 250_000_000 for 25%)
	OSSWeeklyCOGSCap      int64 // per-seat unweighted wholesale USD micros cap per week
	OSSWin5hReqLimit      int64
	OSSDailyReqLimit      int64
	OSSWin5hUncapped      bool // explicit opt-in required when OSSPoolWin5hCap == 0
	OSSWeeklyUncapped     bool // explicit opt-in required when OSSPoolWeeklyCap == 0
	OSSWeeklyCOGSUncapped bool // explicit opt-in required when OSSWeeklyCOGSCap == 0
	OSSWin5hReqsUncapped  bool
	OSSDailyReqsUncapped  bool

	// Lane 2: all_models_bundle (Frontier pool)
	TryAllModelsBundle      bool
	AllModelsHold           int64
	AllModelsConcLimit      int64
	AllModelsMonthlyCap     int64
	AllModelsWeeklyCap      int64
	AllModelsWin5hCap       int64
	AllModelsWeeklyUncapped bool // explicit opt-in required when AllModelsWeeklyCap == 0
	AllModelsWin5hUncapped  bool // explicit opt-in required when AllModelsWin5hCap == 0

	// Lane 3: paid_wallet (opt-in ONLY when billing_mode == bundle_then_wallet)
	AllowWalletFallback bool
	WalletHold          int64
	WalletConcLimit     int64

	// Lane 4: slow_lane_fallback (interactive only: 1 conc, 15 RPM, max 2048 out, weekly COGS cap)
	AllowSlowLaneFallback   bool
	SlowLaneWeeklyCapMicros int64
	SlowLaneWeeklyUncapped  bool // explicit opt-in required when SlowLaneWeeklyCapMicros == 0

	HoldTTL  time.Duration // defaults to DefaultBundleHoldTTL (6m >= 5m request timeout + 60s)
	LeaseTTL time.Duration
}

// BundleReserveResult reports the atomic admission outcome.
type BundleReserveResult struct {
	Status               string `json:"status"`
	FundingSource        string `json:"funding_source,omitempty"`
	HoldUnits            int64  `json:"hold_units,omitempty"`
	HoldMicros           int64  `json:"hold_micros"`
	CampaignHoldMicros   int64  `json:"campaign_hold_micros"`
	AvailableMicros      int64  `json:"available_micros"`
	RequiredMicros       int64  `json:"required_micros"`
	MaxOutputTokensClamp int    `json:"max_output_tokens_clamp,omitempty"`
	SlowLane             bool   `json:"slow_lane,omitempty"`
	Replayed             bool   `json:"replayed,omitempty"`
}

type luaGlobalReserveSpec struct {
	Subject           string `json:"subject"`
	OrgID             string `json:"org_id"`
	DayKey            string `json:"day_key"`
	WeekKey           string `json:"week_key"`
	IsPromo           bool   `json:"is_promo"`
	PromoExpiresAtSec int64  `json:"promo_expires_at_sec"`
	IsTaste           bool   `json:"is_taste"`
	ReserveCampaign   bool   `json:"reserve_campaign"`
	CampaignHold      int64  `json:"campaign_hold"`
	PromoCap          int64  `json:"promo_cap"`
	TasteCap          int64  `json:"taste_cap"`
	TasteDailyCap     int64  `json:"taste_daily_cap"`
	EnvPromoFrozen    bool   `json:"env_promo_frozen"`
	HoldTTLMs         int64  `json:"hold_ttl_ms"`
	TermTTLMs         int64  `json:"term_ttl_ms"`
}

type luaSeatReserveSpec struct {
	Model                 string `json:"model"`
	Surface               string `json:"surface"`
	PeriodKey             string `json:"period_key"`
	WeekKey               string `json:"week_key"`
	DayKey                string `json:"day_key"`
	IsPromo               bool   `json:"is_promo"`
	IsTaste               bool   `json:"is_taste"`
	HadGlobalHold         bool   `json:"had_global_hold"`
	TryOSS                bool   `json:"try_oss"`
	OSSPoolHold           int64  `json:"oss_pool_hold"`
	OSSHoldMicros         int64  `json:"oss_hold_micros"`
	CampaignHold          int64  `json:"campaign_hold"`
	OSSConc               int64  `json:"oss_conc"`
	OSSPoolMonthlyCap     int64  `json:"oss_pool_monthly_cap"`
	OSSPoolWeeklyCap      int64  `json:"oss_pool_weekly_cap"`
	OSSPoolWin5hCap       int64  `json:"oss_pool_win5h_cap"`
	OSSWeeklyCOGSCap      int64  `json:"oss_weekly_cogs_cap"`
	OSSWin5hReqs          int64  `json:"oss_win5h_reqs"`
	OSSDailyReqs          int64  `json:"oss_daily_reqs"`
	OSSWin5hUncapped      int    `json:"oss_win5h_uncapped"`
	OSSWeeklyUncapped     int    `json:"oss_weekly_uncapped"`
	OSSWeeklyCOGSUncapped int    `json:"oss_weekly_cogs_uncapped"`
	OSSWin5hReqsUncapped  int    `json:"oss_win5h_reqs_uncapped"`
	OSSDailyReqsUncapped  int    `json:"oss_daily_reqs_uncapped"`
	TryAllModels          bool   `json:"try_all_models"`
	AllModelsHold         int64  `json:"all_models_hold"`
	AllModelsConc         int64  `json:"all_models_conc"`
	AllMonthlyCap         int64  `json:"all_monthly_cap"`
	AllWeeklyCap          int64  `json:"all_weekly_cap"`
	AllWin5hCap           int64  `json:"all_win5h_cap"`
	AllWeeklyUncapped     int    `json:"all_weekly_uncapped"`
	AllWin5hUncapped      int    `json:"all_win5h_uncapped"`
	AllowWallet           bool   `json:"allow_wallet"`
	WalletHold            int64  `json:"wallet_hold"`
	WalletConc            int64  `json:"wallet_conc"`
	AllowSlowLane         bool   `json:"allow_slow_lane"`
	SlowConc              int64  `json:"slow_conc"`
	SlowRPM               int64  `json:"slow_rpm"`
	SlowMaxOut            int    `json:"slow_max_out"`
	SlowWeeklyCap         int64  `json:"slow_weekly_cap"`
	SlowWeeklyUncapped    int    `json:"slow_weekly_uncapped"`
	Win5hMs               int64  `json:"win5h_ms"`
	SlowRPMMs             int64  `json:"slow_rpm_ms"`
	HoldTTLMs             int64  `json:"hold_ttl_ms"`
	LeaseTTLMs            int64  `json:"lease_ttl_ms"`
	TermTTLMs             int64  `json:"term_ttl_ms"`
}

func boolToInt(b bool) int {
	if b {
		return 1
	}
	return 0
}

// Reserve performs a two-step Redis Cluster CROSSSLOT-safe reservation:
//   - Step 1 ({bundle_global} hash slot): checks dispute/refund revocation,
//     promo_expires_at via Redis TIME, promo freeze kill-switch, and reserves
//     any global promo/taste campaign hold.
//   - Step 2 ({<subject>} hash slot): sweeps expired holds BEFORE replay checks,
//     checks normalized shared OSS pool, weekly COGS cap, rolling 5h window,
//     Frontier pool, wallet, and slow-lane fallback.
//   - Automatic rollback: if Step 2 fails, denies, or chooses a non-campaign lane,
//     any Step 1 global hold is immediately rolled back (with retry outbox fallback).
func (s *BundleQuotaStore) Reserve(ctx context.Context, req BundleReserveRequest) (BundleReserveResult, error) {
	if s == nil || s.client == nil || s.client.closed.Load() || !s.client.Available() {
		return BundleReserveResult{}, ErrBundleQuotaUnavailable
	}
	seatKeys, err := s.seatKeys(req.Subject)
	if err != nil {
		return BundleReserveResult{}, err
	}
	if req.OrgID != "" && validOrg(req.OrgID) != nil {
		return BundleReserveResult{}, ErrInvalidBundleRequest
	}
	if req.Nonce == "" || req.Model == "" || req.WeekKey == "" || req.DayKey == "" {
		return BundleReserveResult{}, ErrInvalidBundleRequest
	}
	if req.OSSPoolHoldUnits < 0 || req.OSSBundleHold < 0 || req.CampaignHold < 0 || req.AllModelsHold < 0 || req.WalletHold < 0 {
		return BundleReserveResult{}, ErrInvalidBundleRequest
	}
	if req.HoldTTL <= 0 {
		req.HoldTTL = DefaultBundleHoldTTL
	}
	if req.LeaseTTL <= 0 {
		req.LeaseTTL = req.HoldTTL
	}
	if req.WalletConcLimit <= 0 {
		req.WalletConcLimit = max(req.OSSConcLimit, max(req.AllModelsConcLimit, 4))
	}
	periodKey := strings.TrimSpace(req.PeriodKey)
	if periodKey == "" {
		periodKey = defaultPeriodKey(s.ServerTime(ctx), req.IsPromo)
	}

	// Step 1: Atomic global check & campaign hold strictly in {bundle_global}.
	needsGlobalCampaignHold := (req.IsPromo || req.IsTaste) && (req.TryOSSBundle || (req.IsPromo && req.AllowSlowLaneFallback))
	globalSpec := luaGlobalReserveSpec{
		Subject:           req.Subject,
		OrgID:             req.OrgID,
		DayKey:            req.DayKey,
		WeekKey:           req.WeekKey,
		IsPromo:           req.IsPromo,
		PromoExpiresAtSec: req.PromoExpiresAtUnix,
		IsTaste:           req.IsTaste,
		ReserveCampaign:   needsGlobalCampaignHold,
		CampaignHold:      req.CampaignHold,
		PromoCap:          s.promoCapMicros,
		TasteCap:          s.tasteCapMicros,
		TasteDailyCap:     s.tasteDailyMicros,
		EnvPromoFrozen:    promoEnvFrozen(),
		HoldTTLMs:         req.HoldTTL.Milliseconds(),
		TermTTLMs:         BundleTerminalTTLMs,
	}
	rawGlobalSpec, err := json.Marshal(globalSpec)
	if err != nil {
		return BundleReserveResult{}, err
	}
	var globalOut []any
	err = s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		var e error
		globalOut, e = bundleGlobalReserveScript.Run(opCtx, rdb, s.globalKeys(),
			string(rawGlobalSpec), req.Nonce).Slice()
		return e
	})
	if err != nil {
		if strings.Contains(err.Error(), "conflicting bundle reservation") {
			return BundleReserveResult{}, ErrBundleTerminalConflict
		}
		return BundleReserveResult{}, fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	if len(globalOut) != 5 {
		return BundleReserveResult{}, fmt.Errorf("%w: invalid global reserve reply len %d", ErrBundleQuotaUnavailable, len(globalOut))
	}
	gStatus, _ := globalOut[0].(string)
	globalHeld := asInt(globalOut[1]) == 1
	gAvail := asInt(globalOut[2])
	gReq := asInt(globalOut[3])
	if gStatus != BundleStatusOK && !strings.HasPrefix(gStatus, "replayed") {
		return BundleReserveResult{
			Status:          gStatus,
			AvailableMicros: gAvail,
			RequiredMicros:  gReq,
		}, nil
	}

	rollbackGlobal := func() {
		if !globalHeld {
			return
		}
		if rbErr := s.globalComplete(context.Background(), req.Nonce, 0, true); rbErr != nil {
			if !errors.Is(rbErr, ErrInvalidBundleRequest) {
				s.enqueueGlobalCancelRetry(req.Nonce, rbErr)
			}
		}
	}

	// Step 2: Atomic per-seat reservation strictly in {<subject>}.
	seatSpec := luaSeatReserveSpec{
		Model:                 req.Model,
		Surface:               NormalizeBundleSurface(req.Surface),
		PeriodKey:             periodKey,
		WeekKey:               req.WeekKey,
		DayKey:                req.DayKey,
		IsPromo:               req.IsPromo,
		IsTaste:               req.IsTaste,
		HadGlobalHold:         globalHeld,
		TryOSS:                req.TryOSSBundle,
		OSSPoolHold:           req.OSSPoolHoldUnits,
		OSSHoldMicros:         req.OSSBundleHold,
		CampaignHold:          req.CampaignHold,
		OSSConc:               req.OSSConcLimit,
		OSSPoolMonthlyCap:     req.OSSPoolMonthlyCap,
		OSSPoolWeeklyCap:      req.OSSPoolWeeklyCap,
		OSSPoolWin5hCap:       req.OSSPoolWin5hCap,
		OSSWeeklyCOGSCap:      req.OSSWeeklyCOGSCap,
		OSSWin5hReqs:          req.OSSWin5hReqLimit,
		OSSDailyReqs:          req.OSSDailyReqLimit,
		OSSWin5hUncapped:      boolToInt(req.OSSWin5hUncapped),
		OSSWeeklyUncapped:     boolToInt(req.OSSWeeklyUncapped),
		OSSWeeklyCOGSUncapped: boolToInt(req.OSSWeeklyCOGSUncapped),
		OSSWin5hReqsUncapped:  boolToInt(req.OSSWin5hReqsUncapped),
		OSSDailyReqsUncapped:  boolToInt(req.OSSDailyReqsUncapped),
		TryAllModels:          req.TryAllModelsBundle,
		AllModelsHold:         req.AllModelsHold,
		AllModelsConc:         req.AllModelsConcLimit,
		AllMonthlyCap:         req.AllModelsMonthlyCap,
		AllWeeklyCap:          req.AllModelsWeeklyCap,
		AllWin5hCap:           req.AllModelsWin5hCap,
		AllWeeklyUncapped:     boolToInt(req.AllModelsWeeklyUncapped),
		AllWin5hUncapped:      boolToInt(req.AllModelsWin5hUncapped),
		AllowWallet:           req.AllowWalletFallback,
		WalletHold:            req.WalletHold,
		WalletConc:            req.WalletConcLimit,
		AllowSlowLane:         req.AllowSlowLaneFallback,
		SlowConc:              SlowLaneMaxConcurrent,
		SlowRPM:               SlowLaneMaxRPM,
		SlowMaxOut:            SlowLaneMaxOutputTokens,
		SlowWeeklyCap:         req.SlowLaneWeeklyCapMicros,
		SlowWeeklyUncapped:    boolToInt(req.SlowLaneWeeklyUncapped),
		Win5hMs:               BundleWindow5hMs,
		SlowRPMMs:             BundleSlowRPMWindowMs,
		HoldTTLMs:             req.HoldTTL.Milliseconds(),
		LeaseTTLMs:            req.LeaseTTL.Milliseconds(),
		TermTTLMs:             BundleTerminalTTLMs,
	}
	rawSeatSpec, err := json.Marshal(seatSpec)
	if err != nil {
		rollbackGlobal()
		return BundleReserveResult{}, err
	}

	var out []any
	err = s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		var e error
		out, e = bundleSeatReserveScript.Run(opCtx, rdb, seatKeys,
			string(rawSeatSpec), req.Nonce).Slice()
		return e
	})
	if err != nil {
		rollbackGlobal()
		if strings.Contains(err.Error(), "conflicting bundle reservation") {
			return BundleReserveResult{}, ErrBundleTerminalConflict
		}
		// Step 2 may have committed on Redis before a transport error/timeout;
		// cancel (or enqueue cancel) so the seat hold & concurrency lease are
		// never orphaned for the full hold TTL.
		if _, cErr := s.Cancel(context.Background(), req.Subject, req.Nonce); cErr != nil && !errors.Is(cErr, ErrInvalidBundleRequest) {
			s.EnqueueSettlementRetry(BundleCompleteRequest{
				Subject:          req.Subject,
				Nonce:            req.Nonce,
				VoidRequestCount: true,
			}, cErr)
		}
		return BundleReserveResult{}, fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	if len(out) != 8 {
		rollbackGlobal()
		return BundleReserveResult{}, fmt.Errorf("%w: invalid seat reserve reply len %d", ErrBundleQuotaUnavailable, len(out))
	}

	status, _ := out[0].(string)
	funding, _ := out[1].(string)
	res := BundleReserveResult{
		Status:               status,
		FundingSource:        funding,
		HoldUnits:            asInt(out[2]),
		HoldMicros:           asInt(out[3]),
		CampaignHoldMicros:   asInt(out[4]),
		AvailableMicros:      asInt(out[5]),
		RequiredMicros:       asInt(out[6]),
		MaxOutputTokensClamp: int(asInt(out[7])),
		SlowLane:             funding == FundingSlowLaneFallback,
	}
	replayed := false
	if strings.HasPrefix(status, "replayed:") {
		res.Status = BundleStatusOK
		res.Replayed = true
		replayed = true
	}

	// Automatic global rollback if seat denied or selected a non-campaign lane.
	keepGlobal := res.Status == BundleStatusOK && (funding == FundingOSSBundle || (funding == FundingSlowLaneFallback && req.IsPromo))
	if globalHeld && !replayed && !keepGlobal {
		rollbackGlobal()
		res.CampaignHoldMicros = 0
	}
	return res, nil
}

// BundleCompleteRequest settles an active pre-flight hold with actual usage
// (or zeros on failure/disconnect), refunding unused hold and releasing the
// concurrency lease atomically across {<subject>} and (when applicable) {bundle_global}.
type BundleCompleteRequest struct {
	Subject              string
	Nonce                string
	Surface              string // optional override; falls back to surface recorded on Reserve
	ActualPoolUnits      int64  // normalized shared OSS pool units (for oss_bundle)
	ActualBundleMicros   int64  // actual USD micros (for per-model telemetry & all_models_bundle)
	ActualCampaignMicros int64  // unweighted wholesale USD micros (for global campaign caps & weekly COGS)
	ActualWalletMicros   int64
	VoidRequestCount     bool // true when upstream failed before generating output
}

// BundleCompleteResult summarizes the settled hold and refunded delta.
type BundleCompleteResult struct {
	FundingSource  string `json:"funding_source"`
	SettledUnits   int64  `json:"settled_units,omitempty"`
	RefundedUnits  int64  `json:"refunded_units,omitempty"`
	SettledMicros  int64  `json:"settled_micros"`
	RefundedMicros int64  `json:"refunded_micros"`
	Idempotent     bool   `json:"idempotent"`
	Overshot       bool   `json:"overshot,omitempty"`
}

func (s *BundleQuotaStore) globalComplete(ctx context.Context, nonce string, actualCampaign int64, voidReq bool) error {
	vInt := 0
	if voidReq {
		vInt = 1
	}
	err := s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		return bundleGlobalCompleteScript.Run(opCtx, rdb, s.globalKeys(),
			nonce, actualCampaign, vInt, BundleTerminalTTLMs).Err()
	})
	if err != nil {
		if strings.Contains(err.Error(), "conflicting bundle terminal") {
			return ErrBundleTerminalConflict
		}
		if strings.Contains(err.Error(), "unknown bundle reservation") {
			return ErrInvalidBundleRequest
		}
		return fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	return nil
}

// Complete is idempotent by nonce. Replaying the exact same terminal values is
// a safe no-op; conflicting values for an already-settled nonce are rejected.
func (s *BundleQuotaStore) Complete(ctx context.Context, req BundleCompleteRequest) (BundleCompleteResult, error) {
	if s == nil || s.client == nil || s.client.closed.Load() || !s.client.Available() {
		return BundleCompleteResult{}, ErrBundleQuotaUnavailable
	}
	seatKeys, err := s.seatKeys(req.Subject)
	if err != nil {
		return BundleCompleteResult{}, err
	}
	if req.Nonce == "" || req.ActualPoolUnits < 0 || req.ActualBundleMicros < 0 || req.ActualCampaignMicros < 0 || req.ActualWalletMicros < 0 {
		return BundleCompleteResult{}, ErrInvalidBundleRequest
	}
	voidReq := 0
	if req.VoidRequestCount {
		voidReq = 1
	}
	surface := ""
	if strings.TrimSpace(req.Surface) != "" {
		surface = NormalizeBundleSurface(req.Surface)
	}

	var out []any
	err = s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		var e error
		out, e = bundleSeatCompleteScript.Run(opCtx, rdb, seatKeys,
			req.Nonce, req.ActualPoolUnits, req.ActualBundleMicros, req.ActualCampaignMicros, req.ActualWalletMicros,
			voidReq, surface, BundleTerminalTTLMs).Slice()
		return e
	})
	if err != nil {
		if strings.Contains(err.Error(), "conflicting bundle terminal") {
			return BundleCompleteResult{}, ErrBundleTerminalConflict
		}
		if strings.Contains(err.Error(), "unknown bundle reservation") {
			return BundleCompleteResult{}, ErrInvalidBundleRequest
		}
		return BundleCompleteResult{}, fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	if len(out) != 8 {
		return BundleCompleteResult{}, fmt.Errorf("%w: invalid complete reply len %d", ErrBundleQuotaUnavailable, len(out))
	}

	funding, _ := out[0].(string)
	res := BundleCompleteResult{
		FundingSource:  funding,
		SettledUnits:   asInt(out[1]),
		RefundedUnits:  asInt(out[2]),
		SettledMicros:  asInt(out[3]),
		RefundedMicros: asInt(out[4]),
		Idempotent:     asInt(out[5]) == 1,
		Overshot:       asInt(out[6]) == 1,
	}
	hadGlobalHold := asInt(out[7]) == 1

	// Always reconcile global campaign hold when hadGlobalHold is true,
	// INCLUDING on idempotent seat Complete replays (e.g. if seat Complete
	// committed before a client timeout and the retry hits the seat terminal
	// marker before globalComplete ever ran). globalComplete is itself idempotent.
	if hadGlobalHold {
		if gErr := s.globalComplete(ctx, req.Nonce, req.ActualCampaignMicros, req.VoidRequestCount); gErr != nil {
			if !errors.Is(gErr, ErrInvalidBundleRequest) {
				s.enqueueGlobalCompleteRetry(req.Nonce, req.ActualCampaignMicros, req.VoidRequestCount, gErr)
			}
		}
	}
	if res.Overshot {
		slog.Warn("bundle settlement overshot pre-flight hold or cap",
			"subject", req.Subject,
			"nonce", req.Nonce,
			"funding", funding,
			"settled_units", res.SettledUnits,
			"settled_micros", res.SettledMicros,
		)
	}
	return res, nil
}

// Cancel voids an active hold with zero charge, refunding 100% of the
// pre-flight hold and releasing its strict concurrency lease immediately.
func (s *BundleQuotaStore) Cancel(ctx context.Context, subject, nonce string) (BundleCompleteResult, error) {
	return s.Complete(ctx, BundleCompleteRequest{
		Subject:          subject,
		Nonce:            nonce,
		VoidRequestCount: true,
	})
}

// BundleQuotaSnapshot exposes durable counters for auditing and testing.
type BundleQuotaSnapshot struct {
	OSSPoolSpentUnits        int64
	OSSPoolHeldUnits         int64
	WeekOSSPoolSpentUnits    int64
	WeekOSSPoolHeldUnits     int64
	WeekOSSCOGSSpentMicros   int64
	WeekOSSCOGSHeldMicros    int64
	ModelSpentMicros         int64
	ModelHeldMicros          int64
	FrontierSpentMicros      int64
	FrontierHeldMicros       int64
	Win5hOSSPoolUnits        int64
	Win5hOSSReqs             int64
	Win5hFrontierMicros      int64
	DailyReqs                int64
	WalletBalanceMicros      int64
	WalletHeldMicros         int64
	PrimaryConcurrency       int64
	SlowLaneConcurrency      int64
	OvershotCount            int64
	ExpiredUnsettledCount    int64
	CampaignPromoSpent       int64
	CampaignPromoHeld        int64
	CampaignTasteSpent       int64
	CampaignTasteHeld        int64
	CampaignTasteDaySpent    int64
	CampaignTasteDayHeld     int64
	CampaignExpiredUnsettled int64
}

func epochFromPeriodKey(periodKey string) string {
	if strings.HasSuffix(strings.TrimSpace(periodKey), ":promo") {
		return "promo"
	}
	return "paid"
}

// Snapshot reads the current counters for subject/period/model/week/day from Redis.
func (s *BundleQuotaStore) Snapshot(ctx context.Context, subject, periodKey, model, weekKey, dayKey string) (BundleQuotaSnapshot, error) {
	seatKeys, err := s.seatKeys(subject)
	if err != nil {
		return BundleQuotaSnapshot{}, err
	}
	if periodKey == "" {
		periodKey = defaultPeriodKey(s.Now(), false)
	}
	gKeys := s.globalKeys()
	var snap BundleQuotaSnapshot
	err = s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		st, err := rdb.HGetAll(opCtx, seatKeys[0]).Result()
		if err != nil {
			return err
		}
		camp, err := rdb.HGetAll(opCtx, gKeys[1]).Result()
		if err != nil {
			return err
		}
		pConc, err := rdb.ZCard(opCtx, seatKeys[4]).Result()
		if err != nil {
			return err
		}
		sConc, err := rdb.ZCard(opCtx, seatKeys[8]).Result()
		if err != nil {
			return err
		}
		parse := func(m map[string]string, k string) int64 {
			v, _ := strconv.ParseInt(m[k], 10, 64)
			return v
		}
		ep := epochFromPeriodKey(periodKey)
		snap = BundleQuotaSnapshot{
			OSSPoolSpentUnits:        parse(st, "spent:pool:oss:"+periodKey),
			OSSPoolHeldUnits:         parse(st, "held:pool:oss:"+periodKey),
			WeekOSSPoolSpentUnits:    parse(st, "spent:week:"+weekKey+":pool:oss"),
			WeekOSSPoolHeldUnits:     parse(st, "held:week:"+weekKey+":pool:oss"),
			WeekOSSCOGSSpentMicros:   parse(st, "spent:week:"+weekKey+":cogs:oss"),
			WeekOSSCOGSHeldMicros:    parse(st, "held:week:"+weekKey+":cogs:oss"),
			ModelSpentMicros:         parse(st, "spent:model:"+periodKey+":"+model),
			ModelHeldMicros:          parse(st, "held:model:"+periodKey+":"+model),
			FrontierSpentMicros:      parse(st, "spent:pool:frontier:"+periodKey),
			FrontierHeldMicros:       parse(st, "held:pool:frontier:"+periodKey),
			Win5hOSSPoolUnits:        parse(st, "win5h_pool:oss:"+ep),
			Win5hOSSReqs:             parse(st, "win5h_reqs:oss:"+ep),
			Win5hFrontierMicros:      parse(st, "win5h_micros:frontier:"+ep),
			DailyReqs:                parse(st, "req_day:"+dayKey+":count"),
			WalletBalanceMicros:      parse(st, "wallet_balance"),
			WalletHeldMicros:         parse(st, "wallet_held"),
			PrimaryConcurrency:       pConc,
			SlowLaneConcurrency:      sConc,
			OvershotCount:            parse(st, "overshot"),
			ExpiredUnsettledCount:    parse(st, "expired_unsettled"),
			CampaignPromoSpent:       parse(camp, "promo_spent"),
			CampaignPromoHeld:        parse(camp, "promo_held"),
			CampaignTasteSpent:       parse(camp, "taste_spent"),
			CampaignTasteHeld:        parse(camp, "taste_held"),
			CampaignTasteDaySpent:    parse(camp, "taste_day:"+dayKey+":spent"),
			CampaignTasteDayHeld:     parse(camp, "taste_day:"+dayKey+":held"),
			CampaignExpiredUnsettled: parse(camp, "expired_unsettled"),
		}
		return nil
	})
	if err != nil {
		return BundleQuotaSnapshot{}, fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	return snap, nil
}

// BundleSurfaceUsage tracks settled spend micros and completed request count
// for one canonical caller surface.
type BundleSurfaceUsage struct {
	SpentMicros int64 `json:"spent_micros"`
	Requests    int64 `json:"requests"`
}

// BundleUsageQuery specifies parameters for an atomic live usage snapshot.
type BundleUsageQuery struct {
	Subject                   string
	OrgID                     string
	PeriodKey                 string    // "<YYYY-MM>:<promo|paid>"
	Model                     string    // optional canonical model or "frontier"
	Window5hScope             string    // "oss" or "frontier"; empty auto-selects from Model
	WeekKey                   string    // non-carryover tranche or ISO week key
	WeekResetsAt              time.Time // exact UTC reset instant for WeekKey
	DayKey                    string    // UTC YYYY-MM-DD
	OSSPoolWin5hLimitUnits    int64     // normalized shared OSS pool 5h limit (0 = uncapped)
	OSSPoolWeeklyLimitUnits   int64     // normalized shared OSS pool weekly limit (0 = uncapped)
	OSSWeeklyCOGSLimitMicros  int64     // per-seat weekly COGS limit in USD micros
	FrontierWin5hLimitMicros  int64     // Frontier 5h USD micro limit (0 = uncapped)
	FrontierWeeklyLimitMicros int64     // Frontier weekly USD micro limit (0 = uncapped)
	Window5hReqsLimit         int64     // 0 = no 5h request cap
	DailyRequestsLimit        int64     // 0 = no daily request cap
}

// BundleUsageSnapshot is the live, pruned, atomic readback of a seat's
// shared OSS pool, Frontier pool, 5-hour rolling window, weekly tranche,
// concurrency, slow-lane state, revocation/freeze flags, and per-surface usage.
type BundleUsageSnapshot struct {
	PeriodKey                  string                        `json:"period_key"`
	OSSPoolUsedUnits           int64                         `json:"oss_pool_used_units"`
	OSSPoolLimitUnits          int64                         `json:"oss_pool_limit_units"`
	OSSPoolUsagePct            float64                       `json:"oss_pool_usage_pct"`
	Window5hUsedUnits          int64                         `json:"window_5h_used_units,omitempty"`
	Window5hLimitUnits         int64                         `json:"window_5h_limit_units,omitempty"`
	Window5hUsedMicros         int64                         `json:"window_5h_used_micros"`
	Window5hLimitMicros        int64                         `json:"window_5h_limit_micros"`
	Window5hPct                *float64                      `json:"window_5h_pct"`
	Window5hResetsAt           string                        `json:"window_5h_resets_at"`
	Window5hReqsUsed           int64                         `json:"window_5h_reqs_used"`
	Window5hReqsLimit          int64                         `json:"window_5h_reqs_limit"`
	WindowWeeklyUsedUnits      int64                         `json:"window_weekly_used_units,omitempty"`
	WindowWeeklyLimitUnits     int64                         `json:"window_weekly_limit_units,omitempty"`
	WindowWeeklyUsedMicros     int64                         `json:"window_weekly_used_micros"`
	WindowWeeklyLimitMicros    int64                         `json:"window_weekly_limit_micros"`
	WindowWeeklyCOGSUsedMicros int64                         `json:"window_weekly_cogs_used_micros,omitempty"`
	WindowWeeklyPct            *float64                      `json:"window_weekly_pct"`
	WindowWeeklyKey            string                        `json:"window_weekly_key"`
	WindowWeeklyResetsAt       string                        `json:"window_weekly_resets_at"`
	UsedMicrosByModel          map[string]int64              `json:"used_micros_by_model"`
	FrontierUsedMicros         int64                         `json:"frontier_used_micros"`
	DailyRequestsUsed          int64                         `json:"daily_requests_used"`
	DailyRequestsLimit         int64                         `json:"daily_requests_limit"`
	ActiveConcurrency          int64                         `json:"active_concurrency"`
	SlowLaneActive             bool                          `json:"slow_lane_active"`
	Revoked                    bool                          `json:"revoked"`
	PromoFrozen                bool                          `json:"promo_frozen"`
	ExpiredUnsettledCount      int64                         `json:"expired_unsettled_count,omitempty"`
	BySurface                  map[string]BundleSurfaceUsage `json:"by_surface"`
	ComputedAt                 string                        `json:"computed_at"`
}

// BundlePromoWeekUsage holds promo campaign spend/holds bucketed by week/tranche key.
type BundlePromoWeekUsage struct {
	SpentMicros int64 `json:"spent_micros"`
	HeldMicros  int64 `json:"held_micros"`
}

// BundleCampaignLimitsUpdate specifies runtime overrides for promotional and
// taste campaign ceilings and expiry (all stored in {bundle_global}:campaign_overrides).
type BundleCampaignLimitsUpdate struct {
	PromoCapMicros       *int64
	TasteCapMicros       *int64
	TasteDailyCapMicros  *int64
	MaxCombinedCapMicros *int64
	PromoExpiresAtUnix   *int64
	Reset                bool
	Reason               string
}

// MaxCampaignOverrideHorizon bounds how far in the future a dynamic promo
// expiry override may be placed relative to Redis TIME.
const MaxCampaignOverrideHorizon = 365 * 24 * time.Hour

type campaignLimitsLuaSpec struct {
	Reset                bool   `json:"reset"`
	PromoCapMicros       int64  `json:"promo_cap_micros,omitempty"`
	TasteCapMicros       int64  `json:"taste_cap_micros,omitempty"`
	TasteDailyCapMicros  int64  `json:"taste_daily_cap_micros,omitempty"`
	MaxCombinedCapMicros int64  `json:"max_combined_cap_micros,omitempty"`
	PromoExpiresAtSec    int64  `json:"promo_expires_at_sec,omitempty"`
	DefaultPromoCap      int64  `json:"default_promo_cap"`
	DefaultTasteCap      int64  `json:"default_taste_cap"`
	DefaultTasteDailyCap int64  `json:"default_taste_daily_cap"`
	Reason               string `json:"reason"`
	EnvFrozen            int    `json:"env_frozen"`
}

// SetCampaignLimits validates and atomically persists dynamic campaign cap and
// expiry overrides via a single Redis Lua script (bundleSetCampaignLimitsScript),
// returning the post-write live BundleCampaignUsageSnapshot atomically.
func (s *BundleQuotaStore) SetCampaignLimits(ctx context.Context, update BundleCampaignLimitsUpdate) (BundleCampaignUsageSnapshot, error) {
	reason := strings.TrimSpace(update.Reason)
	if reason == "" || utf8.RuneCountInString(reason) > 256 || len(reason) > 1024 {
		return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: reason is required (1..256 chars, <=1024 bytes)", ErrInvalidBundleRequest)
	}
	hasOverride := update.PromoCapMicros != nil ||
		update.TasteCapMicros != nil ||
		update.TasteDailyCapMicros != nil ||
		update.MaxCombinedCapMicros != nil ||
		update.PromoExpiresAtUnix != nil
	if update.Reset && hasOverride {
		return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: reset=true cannot be combined with cap or expiry overrides", ErrInvalidBundleRequest)
	}
	if !update.Reset && !hasOverride {
		return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: at least one campaign limit override or reset=true is required", ErrInvalidBundleRequest)
	}
	if !update.Reset &&
		update.PromoCapMicros == nil &&
		update.TasteCapMicros == nil &&
		update.TasteDailyCapMicros == nil &&
		update.PromoExpiresAtUnix == nil &&
		update.MaxCombinedCapMicros != nil {
		return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: max_combined_cap_micros requires a cap or expiry override", ErrInvalidBundleRequest)
	}
	checkCap := func(name string, v *int64) error {
		if v == nil {
			return nil
		}
		if *v <= 0 || *v > MaxCampaignCapMicros {
			return fmt.Errorf("%w: %s must be between 1 and %d micros", ErrInvalidBundleRequest, name, MaxCampaignCapMicros)
		}
		return nil
	}
	if err := checkCap("promo_cap_micros", update.PromoCapMicros); err != nil {
		return BundleCampaignUsageSnapshot{}, err
	}
	if err := checkCap("taste_cap_micros", update.TasteCapMicros); err != nil {
		return BundleCampaignUsageSnapshot{}, err
	}
	if err := checkCap("taste_daily_cap_micros", update.TasteDailyCapMicros); err != nil {
		return BundleCampaignUsageSnapshot{}, err
	}
	if err := checkCap("max_combined_cap_micros", update.MaxCombinedCapMicros); err != nil {
		return BundleCampaignUsageSnapshot{}, err
	}
	if update.PromoExpiresAtUnix != nil && *update.PromoExpiresAtUnix <= 0 {
		return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: promo_expires_at must be a positive UTC timestamp", ErrInvalidBundleRequest)
	}

	envFrozen := 0
	if promoEnvFrozen() {
		envFrozen = 1
	}
	spec := campaignLimitsLuaSpec{
		Reset:                update.Reset,
		DefaultPromoCap:      s.promoCapMicros,
		DefaultTasteCap:      s.tasteCapMicros,
		DefaultTasteDailyCap: s.tasteDailyMicros,
		Reason:               reason,
		EnvFrozen:            envFrozen,
	}
	if update.PromoCapMicros != nil {
		spec.PromoCapMicros = *update.PromoCapMicros
	}
	if update.TasteCapMicros != nil {
		spec.TasteCapMicros = *update.TasteCapMicros
	}
	if update.TasteDailyCapMicros != nil {
		spec.TasteDailyCapMicros = *update.TasteDailyCapMicros
	}
	if update.MaxCombinedCapMicros != nil {
		spec.MaxCombinedCapMicros = *update.MaxCombinedCapMicros
	}
	if update.PromoExpiresAtUnix != nil {
		spec.PromoExpiresAtSec = *update.PromoExpiresAtUnix
	}
	specJSON, err := json.Marshal(spec)
	if err != nil {
		return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: %v", ErrInvalidBundleRequest, err)
	}

	var out []any
	err = s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		var e error
		out, e = bundleSetCampaignLimitsScript.Run(opCtx, rdb, s.globalKeys(), string(specJSON)).Slice()
		return e
	})
	if err != nil {
		return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	if len(out) < 2 {
		return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: invalid set campaign limits reply len %d", ErrBundleQuotaUnavailable, len(out))
	}
	status, _ := out[0].(string)
	if status == "err" {
		code, _ := out[1].(string)
		switch code {
		case "promo_expires_at_past":
			return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: promo_expires_at must be in the future", ErrInvalidBundleRequest)
		case "promo_expires_at_horizon":
			return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: promo_expires_at must be within 365 days", ErrInvalidBundleRequest)
		case "promo_expires_at_non_monotonic":
			return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: promo_expires_at cannot be earlier than the existing override (use reset=true first)", ErrInvalidBundleRequest)
		case "taste_daily_exceeds_taste":
			return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: taste_daily_cap_micros must be <= taste_cap_micros", ErrInvalidBundleRequest)
		case "combined_cap_exceeded":
			return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: promo_cap_micros + taste_cap_micros exceeds max_combined_cap_micros", ErrInvalidBundleRequest)
		default:
			return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: %s", ErrInvalidBundleRequest, code)
		}
	}
	if status != "ok" || len(out) != 5 {
		return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: unexpected set campaign limits status %q (len %d)", ErrBundleQuotaUnavailable, status, len(out))
	}
	snap, err := s.parseCampaignUsageSnapshot(out[1:])
	if err != nil {
		return BundleCampaignUsageSnapshot{}, err
	}
	if update.Reset {
		slog.Info("bundle campaign limits reset",
			"reason", reason,
			"promo_cap_micros", snap.PromoCapMicros,
			"taste_cap_micros", snap.TasteCapMicros,
			"taste_daily_cap_micros", snap.TasteDayCapMicros,
		)
	} else {
		slog.Info("bundle campaign limits updated",
			"reason", reason,
			"promo_cap_micros", snap.PromoCapMicros,
			"taste_cap_micros", snap.TasteCapMicros,
			"taste_daily_cap_micros", snap.TasteDayCapMicros,
			"promo_expires_at_override", snap.PromoExpiresAtOverride,
		)
	}
	return snap, nil
}

// EffectivePromoExpiry returns max(seatExpiryUnix, overrideExpiryUnix) when
// seatExpiryUnix > 0. An unset seatExpiryUnix (<= 0) always stays 0 (fail closed).
func (s *BundleQuotaStore) EffectivePromoExpiry(ctx context.Context, seatExpiryUnix int64) (int64, error) {
	if seatExpiryUnix <= 0 {
		return 0, nil
	}
	var ovExp int64
	err := s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		raw, e := rdb.HGet(opCtx, s.campaignOverridesKey(), "promo_expires_at_sec").Result()
		if errors.Is(e, redis.Nil) {
			return nil
		}
		if e != nil {
			return e
		}
		if parsed, perr := strconv.ParseInt(strings.TrimSpace(raw), 10, 64); perr == nil && parsed > 0 {
			ovExp = parsed
		}
		return nil
	})
	if err != nil {
		return 0, fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	if ovExp > seatExpiryUnix {
		return ovExp, nil
	}
	return seatExpiryUnix, nil
}

// BundleCampaignUsageSnapshot exposes live global promotional & taste campaign
// accounting metrics across all seats.
type BundleCampaignUsageSnapshot struct {
	PromoSpentMicros              int64                           `json:"promo_spent_micros"`
	PromoHeldMicros               int64                           `json:"promo_held_micros"`
	PromoCapMicros                int64                           `json:"promo_cap_micros"`
	ConfiguredPromoCapMicros      int64                           `json:"configured_promo_cap_micros"`
	PromoByWeek                   map[string]BundlePromoWeekUsage `json:"promo_by_week,omitempty"`
	TasteSpentMicros              int64                           `json:"taste_spent_micros"`
	TasteHeldMicros               int64                           `json:"taste_held_micros"`
	TasteCapMicros                int64                           `json:"taste_cap_micros"`
	ConfiguredTasteCapMicros      int64                           `json:"configured_taste_cap_micros"`
	TasteDayKey                   string                          `json:"taste_day_key"`
	TasteDaySpentMicros           int64                           `json:"taste_day_spent_micros"`
	TasteDayHeldMicros            int64                           `json:"taste_day_held_micros"`
	TasteDayCapMicros             int64                           `json:"taste_day_cap_micros"`
	ConfiguredTasteDailyCapMicros int64                           `json:"configured_taste_daily_cap_micros"`
	PromoExpiresAtOverride        string                          `json:"promo_expires_at_override,omitempty"`
	OverrideReason                string                          `json:"override_reason,omitempty"`
	OverrideUpdatedAt             string                          `json:"override_updated_at,omitempty"`
	ExpiredUnsettledCount         int64                           `json:"expired_unsettled_count,omitempty"`
	PromoTranchesConfigured       bool                            `json:"promo_tranches_configured"`
	PromoFrozen                   bool                            `json:"promo_frozen"`
	ComputedAt                    string                          `json:"computed_at"`
}

func bundlePercent(used, limit int64) float64 {
	if limit <= 0 || used <= 0 {
		return 0
	}
	pct := (float64(used) / float64(limit)) * 100.0
	if pct > 100.0 {
		pct = 100.0
	}
	return math.Round(pct*100) / 100
}

func nextMondayUTC(now time.Time) time.Time {
	u := now.UTC()
	offset := (int(u.Weekday()) + 6) % 7
	mon := time.Date(u.Year(), u.Month(), u.Day()-offset, 0, 0, 0, 0, time.UTC)
	return mon.AddDate(0, 0, 7)
}

func parseRedisStringHashPairs(raw any) map[string]string {
	out := make(map[string]string)
	arr, ok := raw.([]any)
	if !ok {
		return out
	}
	for i := 0; i+1 < len(arr); i += 2 {
		k, ok := arr[i].(string)
		if !ok || k == "" {
			continue
		}
		if v, ok := arr[i+1].(string); ok {
			out[k] = v
		}
	}
	return out
}

func parseRedisHashPairs(raw any) map[string]int64 {
	out := make(map[string]int64)
	arr, ok := raw.([]any)
	if !ok {
		return out
	}
	for i := 0; i+1 < len(arr); i += 2 {
		k, ok := arr[i].(string)
		if !ok || k == "" {
			continue
		}
		out[k] = asInt(arr[i+1])
	}
	return out
}

// UsageSnapshot executes two strictly single-slot Lua scripts (seat slot +
// {bundle_global} status slot), pruning expired holds, 5h entries, leases, and
// terminal markers via Redis TIME BEFORE reading. Fails closed if Redis is down.
func (s *BundleQuotaStore) UsageSnapshot(ctx context.Context, q BundleUsageQuery) (BundleUsageSnapshot, error) {
	if s == nil || s.client == nil || s.client.closed.Load() || !s.client.Available() {
		return BundleUsageSnapshot{}, ErrBundleQuotaUnavailable
	}
	seatKeys, err := s.seatKeys(q.Subject)
	if err != nil {
		return BundleUsageSnapshot{}, err
	}
	if q.OrgID != "" && validOrg(q.OrgID) != nil {
		return BundleUsageSnapshot{}, ErrInvalidBundleRequest
	}
	modelScope := strings.ToLower(strings.TrimSpace(q.Model))
	win5hScope := strings.ToLower(strings.TrimSpace(q.Window5hScope))
	if win5hScope == "" {
		if modelScope == "frontier" {
			win5hScope = "frontier"
		} else {
			win5hScope = "oss"
		}
	}

	queryEpoch := epochFromPeriodKey(q.PeriodKey)

	// Step 1: Seat-slot snapshot (pruning with Redis TIME).
	var seatOut []any
	err = s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		var e error
		seatOut, e = bundleSeatUsageSnapshotScript.Run(opCtx, rdb, seatKeys,
			BundleWindow5hMs, BundleSlowRPMWindowMs, win5hScope, queryEpoch).Slice()
		return e
	})
	if err != nil {
		return BundleUsageSnapshot{}, fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	if len(seatOut) != 6 {
		return BundleUsageSnapshot{}, fmt.Errorf("%w: invalid seat usage snapshot reply len %d", ErrBundleQuotaUnavailable, len(seatOut))
	}

	// Step 2: Global-slot revocation & freeze status check.
	envFrozen := 0
	if promoEnvFrozen() {
		envFrozen = 1
	}
	var globalOut []any
	err = s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		var e error
		globalOut, e = bundleGlobalStatusScript.Run(opCtx, rdb, s.globalKeys(),
			q.Subject, q.OrgID, envFrozen).Slice()
		return e
	})
	if err != nil {
		return BundleUsageSnapshot{}, fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	if len(globalOut) != 2 {
		return BundleUsageSnapshot{}, fmt.Errorf("%w: invalid global status reply len %d", ErrBundleQuotaUnavailable, len(globalOut))
	}

	st := parseRedisHashPairs(seatOut[0])
	pConc := asInt(seatOut[1])
	sConc := asInt(seatOut[2])
	sRPM := asInt(seatOut[3])
	oldestMs := asInt(seatOut[4])
	redisNowMs := asInt(seatOut[5])
	revoked := asInt(globalOut[0]) == 1
	promoFrozen := asInt(globalOut[1]) == 1

	now := time.UnixMilli(redisNowMs).UTC()
	dayKey := strings.TrimSpace(q.DayKey)
	if dayKey == "" {
		dayKey = now.Format("2006-01-02")
	}
	periodKey := strings.TrimSpace(q.PeriodKey)
	if periodKey == "" {
		periodKey = defaultPeriodKey(now, false)
	}
	weekKey := strings.TrimSpace(q.WeekKey)
	weekResetsAt := q.WeekResetsAt.UTC()
	if weekKey == "" {
		offset := (int(now.Weekday()) + 6) % 7
		mon := time.Date(now.Year(), now.Month(), now.Day()-offset, 0, 0, 0, 0, time.UTC)
		weekKey = fmt.Sprintf("week-%04d-%02d-%02d", mon.Year(), mon.Month(), mon.Day())
		if weekResetsAt.IsZero() {
			weekResetsAt = mon.AddDate(0, 0, 7)
		}
	} else if weekResetsAt.IsZero() {
		weekResetsAt = nextMondayUTC(now)
	}

	ossPoolUsed := st["spent:pool:oss:"+periodKey] + st["held:pool:oss:"+periodKey]
	frontierUsed := st["spent:pool:frontier:"+periodKey] + st["held:pool:frontier:"+periodKey]

	usedByModel := make(map[string]int64)
	modelSpentPfx := "spent:model:" + periodKey + ":"
	modelHeldPfx := "held:model:" + periodKey + ":"
	fModelSpentPfx := "spent:frontier_model:" + periodKey + ":"
	fModelHeldPfx := "held:frontier_model:" + periodKey + ":"
	for k, v := range st {
		if v <= 0 {
			continue
		}
		switch {
		case strings.HasPrefix(k, modelSpentPfx):
			usedByModel[strings.TrimPrefix(k, modelSpentPfx)] += v
		case strings.HasPrefix(k, modelHeldPfx):
			usedByModel[strings.TrimPrefix(k, modelHeldPfx)] += v
		case strings.HasPrefix(k, fModelSpentPfx):
			usedByModel[strings.TrimPrefix(k, fModelSpentPfx)] += v
		case strings.HasPrefix(k, fModelHeldPfx):
			usedByModel[strings.TrimPrefix(k, fModelHeldPfx)] += v
		}
	}

	var win5hResetsAt time.Time
	if oldestMs > 0 {
		win5hResetsAt = time.UnixMilli(oldestMs + BundleWindow5hMs).UTC()
	} else {
		win5hResetsAt = now.Add(5 * time.Hour).UTC()
	}

	var win5hUsedUnits, win5hLimitUnits int64
	var win5hUsedMicros, win5hLimitMicros int64
	var win5hReqsUsed int64
	var win5hPct *float64
	if win5hScope == "frontier" {
		win5hUsedMicros = st["win5h_micros:frontier:"+queryEpoch]
		win5hLimitMicros = q.FrontierWin5hLimitMicros
		win5hReqsUsed = st["win5h_reqs:frontier:"+queryEpoch]
		if win5hLimitMicros > 0 {
			p := bundlePercent(win5hUsedMicros, win5hLimitMicros)
			win5hPct = &p
		}
	} else {
		win5hUsedUnits = st["win5h_pool:oss:"+queryEpoch]
		win5hLimitUnits = q.OSSPoolWin5hLimitUnits
		win5hReqsUsed = st["win5h_reqs:oss:"+queryEpoch]
		if win5hLimitUnits > 0 {
			p := bundlePercent(win5hUsedUnits, win5hLimitUnits)
			win5hPct = &p
		} else if q.Window5hReqsLimit > 0 {
			p := bundlePercent(win5hReqsUsed, q.Window5hReqsLimit)
			win5hPct = &p
		}
	}

	weekOSSUsedUnits := st["spent:week:"+weekKey+":pool:oss"] + st["held:week:"+weekKey+":pool:oss"]
	weekOSSCOGSUsed := st["spent:week:"+weekKey+":cogs:oss"] + st["held:week:"+weekKey+":cogs:oss"]
	weekFrontierUsed := st["spent:week:"+weekKey+":pool:frontier"] + st["held:week:"+weekKey+":pool:frontier"]

	var winWeeklyUsedUnits, winWeeklyLimitUnits int64
	var winWeeklyUsedMicros, winWeeklyLimitMicros int64
	var winWeeklyPct *float64
	if modelScope == "frontier" {
		winWeeklyUsedMicros = weekFrontierUsed
		winWeeklyLimitMicros = q.FrontierWeeklyLimitMicros
		if winWeeklyLimitMicros > 0 {
			p := bundlePercent(winWeeklyUsedMicros, winWeeklyLimitMicros)
			winWeeklyPct = &p
		}
	} else {
		winWeeklyUsedUnits = weekOSSUsedUnits
		winWeeklyLimitUnits = q.OSSPoolWeeklyLimitUnits
		winWeeklyUsedMicros = weekOSSCOGSUsed
		winWeeklyLimitMicros = q.OSSWeeklyCOGSLimitMicros
		maxWkPct := -1.0
		if winWeeklyLimitUnits > 0 {
			p := bundlePercent(winWeeklyUsedUnits, winWeeklyLimitUnits)
			if p > maxWkPct {
				maxWkPct = p
			}
		}
		if q.OSSWeeklyCOGSLimitMicros > 0 {
			p := bundlePercent(weekOSSCOGSUsed, q.OSSWeeklyCOGSLimitMicros)
			if p > maxWkPct {
				maxWkPct = p
			}
		}
		if modelScope == "" && q.FrontierWeeklyLimitMicros > 0 {
			p := bundlePercent(weekFrontierUsed, q.FrontierWeeklyLimitMicros)
			if p > maxWkPct {
				maxWkPct = p
			}
		}
		if maxWkPct >= 0 {
			p := maxWkPct
			winWeeklyPct = &p
		}
	}

	bySurface := map[string]BundleSurfaceUsage{
		SurfaceOmegaTUI: {
			SpentMicros: st["spent:surface:"+SurfaceOmegaTUI],
			Requests:    st["reqs:surface:"+SurfaceOmegaTUI],
		},
		SurfaceOmegaConsole: {
			SpentMicros: st["spent:surface:"+SurfaceOmegaConsole],
			Requests:    st["reqs:surface:"+SurfaceOmegaConsole],
		},
		SurfaceOmegaEval: {
			SpentMicros: st["spent:surface:"+SurfaceOmegaEval],
			Requests:    st["reqs:surface:"+SurfaceOmegaEval],
		},
		SurfaceAPI: {
			SpentMicros: st["spent:surface:"+SurfaceAPI],
			Requests:    st["reqs:surface:"+SurfaceAPI],
		},
	}

	return BundleUsageSnapshot{
		PeriodKey:                  periodKey,
		OSSPoolUsedUnits:           ossPoolUsed,
		OSSPoolLimitUnits:          BundlePoolFullUnits,
		OSSPoolUsagePct:            bundlePercent(ossPoolUsed, BundlePoolFullUnits),
		Window5hUsedUnits:          win5hUsedUnits,
		Window5hLimitUnits:         win5hLimitUnits,
		Window5hUsedMicros:         win5hUsedMicros,
		Window5hLimitMicros:        win5hLimitMicros,
		Window5hPct:                win5hPct,
		Window5hResetsAt:           win5hResetsAt.Format(time.RFC3339),
		Window5hReqsUsed:           win5hReqsUsed,
		Window5hReqsLimit:          q.Window5hReqsLimit,
		WindowWeeklyUsedUnits:      winWeeklyUsedUnits,
		WindowWeeklyLimitUnits:     winWeeklyLimitUnits,
		WindowWeeklyUsedMicros:     winWeeklyUsedMicros,
		WindowWeeklyLimitMicros:    winWeeklyLimitMicros,
		WindowWeeklyCOGSUsedMicros: weekOSSCOGSUsed,
		WindowWeeklyPct:            winWeeklyPct,
		WindowWeeklyKey:            weekKey,
		WindowWeeklyResetsAt:       weekResetsAt.Format(time.RFC3339),
		UsedMicrosByModel:          usedByModel,
		FrontierUsedMicros:         frontierUsed,
		DailyRequestsUsed:          st["req_day:"+dayKey+":count"],
		DailyRequestsLimit:         q.DailyRequestsLimit,
		ActiveConcurrency:          pConc + sConc,
		SlowLaneActive:             sConc > 0 || sRPM > 0,
		Revoked:                    revoked,
		PromoFrozen:                promoFrozen,
		ExpiredUnsettledCount:      st["expired_unsettled"],
		BySurface:                  bySurface,
		ComputedAt:                 now.Format(time.RFC3339),
	}, nil
}

// CampaignUsageSnapshot returns live global campaign metrics across all seats
// (pruning expired global holds via Redis TIME first; strictly {bundle_global} slot).
func (s *BundleQuotaStore) CampaignUsageSnapshot(ctx context.Context) (BundleCampaignUsageSnapshot, error) {
	if s == nil || s.client == nil || s.client.closed.Load() || !s.client.Available() {
		return BundleCampaignUsageSnapshot{}, ErrBundleQuotaUnavailable
	}
	envFrozen := 0
	if promoEnvFrozen() {
		envFrozen = 1
	}
	var out []any
	err := s.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		var e error
		out, e = bundleCampaignSnapshotScript.Run(opCtx, rdb, s.globalKeys(), envFrozen).Slice()
		return e
	})
	if err != nil {
		return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: %v", ErrBundleQuotaUnavailable, err)
	}
	return s.parseCampaignUsageSnapshot(out)
}

func (s *BundleQuotaStore) parseCampaignUsageSnapshot(out []any) (BundleCampaignUsageSnapshot, error) {
	if len(out) != 4 {
		return BundleCampaignUsageSnapshot{}, fmt.Errorf("%w: invalid campaign snapshot reply len %d", ErrBundleQuotaUnavailable, len(out))
	}
	camp := parseRedisHashPairs(out[0])
	now := time.UnixMilli(asInt(out[2])).UTC()
	dayKey := now.Format("2006-01-02")
	ovStr := parseRedisStringHashPairs(out[3])
	effPromoCap := s.promoCapMicros
	if v, perr := strconv.ParseInt(strings.TrimSpace(ovStr["promo_cap_micros"]), 10, 64); perr == nil && v > 0 {
		effPromoCap = v
	}
	effTasteCap := s.tasteCapMicros
	if v, perr := strconv.ParseInt(strings.TrimSpace(ovStr["taste_cap_micros"]), 10, 64); perr == nil && v > 0 {
		effTasteCap = v
	}
	effTasteDailyCap := s.tasteDailyMicros
	if v, perr := strconv.ParseInt(strings.TrimSpace(ovStr["taste_daily_cap_micros"]), 10, 64); perr == nil && v > 0 {
		effTasteDailyCap = v
	}
	promoExpOverride := ""
	if v, perr := strconv.ParseInt(strings.TrimSpace(ovStr["promo_expires_at_sec"]), 10, 64); perr == nil && v > 0 {
		promoExpOverride = time.Unix(v, 0).UTC().Format(time.RFC3339)
	}
	overrideUpdatedAt := ""
	if v, perr := strconv.ParseInt(strings.TrimSpace(ovStr["updated_at_sec"]), 10, 64); perr == nil && v > 0 {
		overrideUpdatedAt = time.Unix(v, 0).UTC().Format(time.RFC3339)
	} else {
		overrideUpdatedAt = ovStr["updated_at"]
	}
	var promoByWeek map[string]BundlePromoWeekUsage
	for k, v := range camp {
		if !strings.HasPrefix(k, "promo_week:") {
			continue
		}
		rest := strings.TrimPrefix(k, "promo_week:")
		switch {
		case strings.HasSuffix(rest, ":spent"):
			wk := strings.TrimSuffix(rest, ":spent")
			if promoByWeek == nil {
				promoByWeek = make(map[string]BundlePromoWeekUsage)
			}
			entry := promoByWeek[wk]
			entry.SpentMicros += v
			promoByWeek[wk] = entry
		case strings.HasSuffix(rest, ":held"):
			wk := strings.TrimSuffix(rest, ":held")
			if promoByWeek == nil {
				promoByWeek = make(map[string]BundlePromoWeekUsage)
			}
			entry := promoByWeek[wk]
			entry.HeldMicros += v
			promoByWeek[wk] = entry
		}
	}
	return BundleCampaignUsageSnapshot{
		PromoSpentMicros:              camp["promo_spent"],
		PromoHeldMicros:               camp["promo_held"],
		PromoCapMicros:                effPromoCap,
		ConfiguredPromoCapMicros:      s.promoCapMicros,
		PromoByWeek:                   promoByWeek,
		TasteSpentMicros:              camp["taste_spent"],
		TasteHeldMicros:               camp["taste_held"],
		TasteCapMicros:                effTasteCap,
		ConfiguredTasteCapMicros:      s.tasteCapMicros,
		TasteDayKey:                   dayKey,
		TasteDaySpentMicros:           camp["taste_day:"+dayKey+":spent"],
		TasteDayHeldMicros:            camp["taste_day:"+dayKey+":held"],
		TasteDayCapMicros:             effTasteDailyCap,
		ConfiguredTasteDailyCapMicros: s.tasteDailyMicros,
		PromoExpiresAtOverride:        promoExpOverride,
		OverrideReason:                ovStr["reason"],
		OverrideUpdatedAt:             overrideUpdatedAt,
		ExpiredUnsettledCount:         camp["expired_unsettled"],
		PromoFrozen:                   asInt(out[1]) == 1,
		ComputedAt:                    now.Format(time.RFC3339),
	}, nil
}

// ---------------------------------------------------------------------------
// Single-Slot Atomic Redis Lua Scripts (Zero CROSSSLOT)
// ---------------------------------------------------------------------------

const bundleLuaTimeAndMath = `
local function redis_now_sec_ms()
  local t = redis.call('TIME')
  local sec = tonumber(t[1])
  local usec = tonumber(t[2])
  return sec, sec * 1000 + math.floor(usec / 1000)
end
local function hnum(key, field)
  return tonumber(redis.call('HGET', key, field) or '0') or 0
end
local function hdec_floor(key, field, amt)
  if amt <= 0 then return end
  local cur = hnum(key, field)
  local nxt = cur - amt
  if nxt < 0 then nxt = 0 end
  redis.call('HSET', key, field, string.format('%d', nxt))
end
local function hinc(key, field, amt)
  if amt <= 0 then return end
  redis.call('HINCRBY', key, field, amt)
end
local function is_truthy(raw)
  if not raw then return false end
  local s = string.lower(raw)
  return s ~= '' and s ~= '0' and s ~= 'false' and s ~= 'off' and s ~= 'no'
end
local function sweep_expired_terminals(termHash, termExpZset, nowMs)
  for _ = 1, 16 do
    local old = redis.call('ZRANGEBYSCORE', termExpZset, '-inf', nowMs, 'LIMIT', 0, 64)
    if #old == 0 then break end
    for _, id in ipairs(old) do
      redis.call('HDEL', termHash, id)
      redis.call('ZREM', termExpZset, id)
    end
  end
end
`

// bundleStrictLeaseScript uses Redis TIME strictly on 1 key.
var bundleStrictLeaseScript = redis.NewScript(bundleLuaTimeAndMath + `
local _, nowMs = redis_now_sec_ms()
local limit = tonumber(ARGV[1])
local leaseID = ARGV[2]
local ttlMs = tonumber(ARGV[3])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', nowMs)
if redis.call('ZSCORE', KEYS[1], leaseID) then
  redis.call('ZADD', KEYS[1], nowMs + ttlMs, leaseID)
  return 1
end
if redis.call('ZCARD', KEYS[1]) >= limit then
  return 0
end
redis.call('ZADD', KEYS[1], nowMs + ttlMs, leaseID)
return 1
`)

// Global-slot helpers: KEYS[1..7] all share {bundle_global}.
const bundleGlobalLuaCommon = bundleLuaTimeAndMath + `
-- When a global campaign hold expires unsettled (gateway crash or extended Redis
-- outage beyond hold TTL), fail closed by charging the reserved campaign hold to
-- spent and recording expired_unsettled so crashes never leak free campaign usage.
local function expire_global_hold(id, h)
  if h.is_promo and h.campaign_hold and h.campaign_hold > 0 then
    hdec_floor(KEYS[2], 'promo_held', h.campaign_hold)
    hinc(KEYS[2], 'promo_spent', h.campaign_hold)
    if h.week_key and h.week_key ~= '' then
      hdec_floor(KEYS[2], 'promo_week:' .. h.week_key .. ':held', h.campaign_hold)
      hinc(KEYS[2], 'promo_week:' .. h.week_key .. ':spent', h.campaign_hold)
    end
  end
  if h.is_taste and h.campaign_hold and h.campaign_hold > 0 then
    hdec_floor(KEYS[2], 'taste_held', h.campaign_hold)
    hdec_floor(KEYS[2], 'taste_day:' .. h.day_key .. ':held', h.campaign_hold)
    hinc(KEYS[2], 'taste_spent', h.campaign_hold)
    hinc(KEYS[2], 'taste_day:' .. h.day_key .. ':spent', h.campaign_hold)
  end
  hinc(KEYS[2], 'expired_unsettled', 1)
  redis.call('HDEL', KEYS[4], id)
  redis.call('ZREM', KEYS[5], id)
end
local function sweep_expired_global_holds(nowMs)
  for _ = 1, 32 do
    local expired = redis.call('ZRANGEBYSCORE', KEYS[5], '-inf', nowMs, 'LIMIT', 0, 64)
    if #expired == 0 then break end
    for _, id in ipairs(expired) do
      local raw = redis.call('HGET', KEYS[4], id)
      if raw then
        expire_global_hold(id, cjson.decode(raw))
      else
        redis.call('ZREM', KEYS[5], id)
      end
    end
  end
end
local function is_subject_or_org_revoked(subject, orgID)
  if subject ~= '' and is_truthy(redis.call('HGET', KEYS[3], subject)) then
    return true
  end
  if orgID ~= '' and is_truthy(redis.call('HGET', KEYS[3], orgID)) then
    return true
  end
  return false
end
`

var bundleGlobalReserveScript = redis.NewScript(bundleGlobalLuaCommon + `
local spec = cjson.decode(ARGV[1])
local nonce = ARGV[2]
local nowSec, nowMs = redis_now_sec_ms()

-- Sweep expired global holds & expired terminal markers BEFORE replay checks.
sweep_expired_global_holds(nowMs)
sweep_expired_terminals(KEYS[6], KEYS[7], nowMs)

-- 0. Instant dispute / refund / admin revocation check.
if is_subject_or_org_revoked(spec.subject or '', spec.org_id or '') then
  return {'bundle_revoked', 0, 0, 0, string.format('%.0f', nowMs)}
end

-- 1. Promo expiry check using authoritative Redis TIME against the seat's own
-- promo_expires_at_sec (never blanket-extended by campaign-level overrides).
if spec.is_promo and not spec.is_taste then
  local seatExp = spec.promo_expires_at_sec or 0
  if seatExp <= 0 or nowSec >= seatExp then
    return {'promo_expired', 0, 0, 0, string.format('%.0f', nowMs)}
  end
end

-- 2. Global promo/taste freeze kill-switch.
if spec.is_promo or spec.is_taste then
  if spec.env_promo_frozen or is_truthy(redis.call('GET', KEYS[1])) then
    return {'promo_frozen', 0, 0, spec.campaign_hold or 0, string.format('%.0f', nowMs)}
  end
end

-- 3. Terminal check.
if redis.call('HEXISTS', KEYS[6], nonce) == 1 then
  return {'terminal', 0, 0, 0, string.format('%.0f', nowMs)}
end

-- 4. Active hold replay check.
local existing = redis.call('HGET', KEYS[4], nonce)
if existing then
  local eh = cjson.decode(existing)
  if eh.day_key ~= spec.day_key then
    return redis.error_reply('conflicting bundle reservation')
  end
  return {'replayed', 1, 0, 0, string.format('%.0f', nowMs)}
end

-- 5. Reserve global promo/taste campaign hold when required (fail closed on 0 cap).
if not spec.reserve_campaign then
  return {'ok', 0, 0, 0, string.format('%.0f', nowMs)}
end

local campHold = spec.campaign_hold or 0
if spec.is_promo then
  local effPromoCap = hnum(KEYS[9], 'promo_cap_micros')
  if effPromoCap <= 0 then
    effPromoCap = spec.promo_cap or 0
  end
  if effPromoCap <= 0 then
    return {'campaign_cap_exhausted', 0, 0, campHold, string.format('%.0f', nowMs)}
  end
  local used = hnum(KEYS[2], 'promo_spent') + hnum(KEYS[2], 'promo_held')
  if used + campHold > effPromoCap then
    return {'campaign_cap_exhausted', 0, math.max(0, effPromoCap - used), campHold, string.format('%.0f', nowMs)}
  end
end
if spec.is_taste then
  local effTasteCap = hnum(KEYS[9], 'taste_cap_micros')
  if effTasteCap <= 0 then
    effTasteCap = spec.taste_cap or 0
  end
  local effTasteDailyCap = hnum(KEYS[9], 'taste_daily_cap_micros')
  if effTasteDailyCap <= 0 then
    effTasteDailyCap = spec.taste_daily_cap or 0
  end
  if effTasteCap <= 0 or effTasteDailyCap <= 0 then
    return {'campaign_cap_exhausted', 0, 0, campHold, string.format('%.0f', nowMs)}
  end
  local used = hnum(KEYS[2], 'taste_spent') + hnum(KEYS[2], 'taste_held')
  if used + campHold > effTasteCap then
    return {'campaign_cap_exhausted', 0, math.max(0, effTasteCap - used), campHold, string.format('%.0f', nowMs)}
  end
  local dused = hnum(KEYS[2], 'taste_day:' .. spec.day_key .. ':spent') + hnum(KEYS[2], 'taste_day:' .. spec.day_key .. ':held')
  if dused + campHold > effTasteDailyCap then
    return {'campaign_cap_exhausted', 0, math.max(0, effTasteDailyCap - dused), campHold, string.format('%.0f', nowMs)}
  end
end

if spec.is_promo and campHold > 0 then
  hinc(KEYS[2], 'promo_held', campHold)
  if spec.week_key and spec.week_key ~= '' then
    hinc(KEYS[2], 'promo_week:' .. spec.week_key .. ':held', campHold)
  end
end
if spec.is_taste and campHold > 0 then
  hinc(KEYS[2], 'taste_held', campHold)
  hinc(KEYS[2], 'taste_day:' .. spec.day_key .. ':held', campHold)
end
redis.call('HSET', KEYS[4], nonce, cjson.encode({
  day_key = spec.day_key,
  week_key = spec.week_key or '',
  is_promo = spec.is_promo,
  is_taste = spec.is_taste,
  campaign_hold = campHold
}))
redis.call('ZADD', KEYS[5], nowMs + (spec.hold_ttl_ms or 360000), nonce)
return {'ok', 1, 0, 0, string.format('%.0f', nowMs)}
`)

var bundleGlobalCompleteScript = redis.NewScript(bundleGlobalLuaCommon + `
local nonce = ARGV[1]
local actualCampaign = tonumber(ARGV[2]) or 0
local voidReq = tonumber(ARGV[3]) or 0
local termTTLMs = tonumber(ARGV[4]) or 604800000
local _, nowMs = redis_now_sec_ms()

sweep_expired_global_holds(nowMs)
sweep_expired_terminals(KEYS[6], KEYS[7], nowMs)

local prevRaw = redis.call('HGET', KEYS[6], nonce)
if prevRaw then
  local prev = cjson.decode(prevRaw)
  if prev.ac ~= actualCampaign or prev.vr ~= voidReq then
    return redis.error_reply('conflicting bundle terminal')
  end
  return 1
end

local holdRaw = redis.call('HGET', KEYS[4], nonce)
if not holdRaw then
  return redis.error_reply('unknown bundle reservation')
end
local h = cjson.decode(holdRaw)
if h.is_promo then
  hdec_floor(KEYS[2], 'promo_held', h.campaign_hold or 0)
  if h.week_key and h.week_key ~= '' then
    hdec_floor(KEYS[2], 'promo_week:' .. h.week_key .. ':held', h.campaign_hold or 0)
  end
  if voidReq == 0 and actualCampaign > 0 then
    hinc(KEYS[2], 'promo_spent', actualCampaign)
    if h.week_key and h.week_key ~= '' then
      hinc(KEYS[2], 'promo_week:' .. h.week_key .. ':spent', actualCampaign)
    end
  end
end
if h.is_taste then
  hdec_floor(KEYS[2], 'taste_held', h.campaign_hold or 0)
  hdec_floor(KEYS[2], 'taste_day:' .. h.day_key .. ':held', h.campaign_hold or 0)
  if voidReq == 0 and actualCampaign > 0 then
    hinc(KEYS[2], 'taste_spent', actualCampaign)
    hinc(KEYS[2], 'taste_day:' .. h.day_key .. ':spent', actualCampaign)
  end
end
redis.call('HDEL', KEYS[4], nonce)
redis.call('ZREM', KEYS[5], nonce)
redis.call('HSET', KEYS[6], nonce, cjson.encode({ac = actualCampaign, vr = voidReq}))
redis.call('ZADD', KEYS[7], nowMs + termTTLMs, nonce)
redis.call('PEXPIRE', KEYS[6], termTTLMs * 2)
redis.call('PEXPIRE', KEYS[7], termTTLMs * 2)
return 1
`)

var bundleGlobalSetRevokedScript = redis.NewScript(bundleGlobalLuaCommon + `
local target = ARGV[1] or ''
local revFlag = tonumber(ARGV[2]) or 0
local reason = ARGV[3] or 'revoked'
local updatedAtMs = tonumber(ARGV[4]) or 0
if target == '' then
  return {0, 0}
end
if updatedAtMs > 0 then
  local curVer = tonumber(redis.call('HGET', KEYS[8], target) or '0') or 0
  if updatedAtMs < curVer then
    return {0, curVer}
  end
  if updatedAtMs == curVer and revFlag == 0 and is_truthy(redis.call('HGET', KEYS[3], target)) then
    return {0, curVer}
  end
  redis.call('HSET', KEYS[8], target, string.format('%d', updatedAtMs))
end
if revFlag == 1 then
  redis.call('HSET', KEYS[3], target, reason)
else
  redis.call('HDEL', KEYS[3], target)
end
return {1, updatedAtMs}
`)

var bundleGlobalStatusScript = redis.NewScript(bundleGlobalLuaCommon + `
local subject = ARGV[1] or ''
local orgID = ARGV[2] or ''
local envFrozen = tonumber(ARGV[3]) or 0
local revoked = 0
if is_subject_or_org_revoked(subject, orgID) then
  revoked = 1
end
local frozen = 0
if envFrozen == 1 or is_truthy(redis.call('GET', KEYS[1])) then
  frozen = 1
end
return {revoked, frozen}
`)

var bundleCampaignSnapshotScript = redis.NewScript(bundleGlobalLuaCommon + `
local envFrozen = tonumber(ARGV[1]) or 0
local _, nowMs = redis_now_sec_ms()
sweep_expired_global_holds(nowMs)
sweep_expired_terminals(KEYS[6], KEYS[7], nowMs)
local campArr = redis.call('HGETALL', KEYS[2])
local ovArr = redis.call('HGETALL', KEYS[9])
local frozen = 0
if envFrozen == 1 or is_truthy(redis.call('GET', KEYS[1])) then
  frozen = 1
end
return {campArr, frozen, string.format('%.0f', nowMs), ovArr}
`)

var bundleSetCampaignLimitsScript = redis.NewScript(bundleGlobalLuaCommon + `
local spec = cjson.decode(ARGV[1])
local nowSec, nowMs = redis_now_sec_ms()
sweep_expired_global_holds(nowMs)
sweep_expired_terminals(KEYS[6], KEYS[7], nowMs)
local frozen = 0
if (spec.env_frozen or 0) == 1 or is_truthy(redis.call('GET', KEYS[1])) then
  frozen = 1
end
if spec.reset then
  redis.call('DEL', KEYS[9])
  return {'ok', redis.call('HGETALL', KEYS[2]), frozen, string.format('%.0f', nowMs), {}}
end

local newExp = spec.promo_expires_at_sec or 0
if newExp > 0 then
  if newExp <= nowSec then
    return {'err', 'promo_expires_at_past'}
  end
  if newExp > nowSec + (365 * 86400) then
    return {'err', 'promo_expires_at_horizon'}
  end
  local existingExp = hnum(KEYS[9], 'promo_expires_at_sec')
  if existingExp > 0 and newExp < existingExp then
    return {'err', 'promo_expires_at_non_monotonic'}
  end
end

local effPromoCap = spec.promo_cap_micros or 0
if effPromoCap <= 0 then
  effPromoCap = hnum(KEYS[9], 'promo_cap_micros')
end
if effPromoCap <= 0 then
  effPromoCap = spec.default_promo_cap or 0
end

local effTasteCap = spec.taste_cap_micros or 0
if effTasteCap <= 0 then
  effTasteCap = hnum(KEYS[9], 'taste_cap_micros')
end
if effTasteCap <= 0 then
  effTasteCap = spec.default_taste_cap or 0
end

local effTasteDailyCap = spec.taste_daily_cap_micros or 0
if effTasteDailyCap <= 0 then
  effTasteDailyCap = hnum(KEYS[9], 'taste_daily_cap_micros')
end
if effTasteDailyCap <= 0 then
  effTasteDailyCap = spec.default_taste_daily_cap or 0
end

if effTasteDailyCap > effTasteCap then
  return {'err', 'taste_daily_exceeds_taste'}
end
local maxCombined = spec.max_combined_cap_micros or 0
if maxCombined > 0 and (effPromoCap + effTasteCap > maxCombined) then
  return {'err', 'combined_cap_exceeded'}
end

local fields = {'reason', spec.reason or '', 'updated_at_sec', string.format('%d', nowSec)}
if (spec.promo_cap_micros or 0) > 0 then
  table.insert(fields, 'promo_cap_micros')
  table.insert(fields, string.format('%d', spec.promo_cap_micros))
end
if (spec.taste_cap_micros or 0) > 0 then
  table.insert(fields, 'taste_cap_micros')
  table.insert(fields, string.format('%d', spec.taste_cap_micros))
end
if (spec.taste_daily_cap_micros or 0) > 0 then
  table.insert(fields, 'taste_daily_cap_micros')
  table.insert(fields, string.format('%d', spec.taste_daily_cap_micros))
end
if newExp > 0 then
  table.insert(fields, 'promo_expires_at_sec')
  table.insert(fields, string.format('%d', newExp))
end
redis.call('HDEL', KEYS[9], 'updated_at')
redis.call('HSET', KEYS[9], unpack(fields))
return {'ok', redis.call('HGETALL', KEYS[2]), frozen, string.format('%.0f', nowMs), redis.call('HGETALL', KEYS[9])}
`)

// Per-seat helpers: KEYS[1..10] all share {<subject>}.
const bundleSeatLuaCommon = bundleLuaTimeAndMath + `
local function epoch_conc_member(epoch, id)
  return (epoch or 'paid') .. '|' .. id
end
local function epoch_conc_count(key, epoch)
  local pfx = (epoch or 'paid') .. '|'
  local pfxLen = string.len(pfx)
  local members = redis.call('ZRANGE', key, 0, -1)
  local count = 0
  for _, m in ipairs(members) do
    if string.sub(m, 1, pfxLen) == pfx then
      count = count + 1
    end
  end
  return count
end
local function remove_conc_member(key, epoch, id)
  redis.call('ZREM', key, epoch_conc_member(epoch, id))
  redis.call('ZREM', key, id)
end
local function sweep_win5h(nowMs, winMs)
  local cutoff = nowMs - winMs
  for _ = 1, 64 do
    local old = redis.call('ZRANGEBYSCORE', KEYS[6], '-inf', cutoff, 'LIMIT', 0, 128)
    if #old == 0 then break end
    for _, id in ipairs(old) do
      local raw = redis.call('HGET', KEYS[7], id)
      if raw then
        local rec = cjson.decode(raw)
        local ep = rec.epoch or 'paid'
        if rec.scope == 'oss' then
          if rec.units and rec.units > 0 then
            hdec_floor(KEYS[1], 'win5h_pool:oss:' .. ep, rec.units)
          end
          if rec.reqs and rec.reqs > 0 then
            hdec_floor(KEYS[1], 'win5h_reqs:oss:' .. ep, rec.reqs)
          end
        else
          if rec.micros and rec.micros > 0 then
            hdec_floor(KEYS[1], 'win5h_micros:' .. rec.scope .. ':' .. ep, rec.micros)
          end
          if rec.reqs and rec.reqs > 0 then
            hdec_floor(KEYS[1], 'win5h_reqs:' .. rec.scope .. ':' .. ep, rec.reqs)
          end
        end
        redis.call('HDEL', KEYS[7], id)
      end
      redis.call('ZREM', KEYS[6], id)
    end
  end
end
-- When a seat hold expires unsettled (gateway crash or Redis outage exceeding
-- hold TTL >= 6m), fail closed by charging the conservative hold amount as spent,
-- releasing its concurrency lease, keeping its 5h window accounting intact, and
-- incrementing expired_unsettled so outages/crashes never hand out free usage.
local function expire_seat_hold(id, h)
  local ep = h.epoch or (h.is_promo and 'promo' or 'paid')
  if h.funding == 'oss_bundle' then
    local poolHold = h.pool_hold or 0
    local holdMicros = h.hold_micros or 0
    local campHold = h.campaign_hold or 0
    hdec_floor(KEYS[1], 'held:pool:oss:' .. h.period_key, poolHold)
    hdec_floor(KEYS[1], 'held:week:' .. h.week_key .. ':pool:oss', poolHold)
    hdec_floor(KEYS[1], 'held:week:' .. h.week_key .. ':cogs:oss', campHold)
    hdec_floor(KEYS[1], 'held:model:' .. h.period_key .. ':' .. h.model, holdMicros)
    if poolHold > 0 then
      hinc(KEYS[1], 'spent:pool:oss:' .. h.period_key, poolHold)
      hinc(KEYS[1], 'spent:week:' .. h.week_key .. ':pool:oss', poolHold)
    end
    if campHold > 0 then
      hinc(KEYS[1], 'spent:week:' .. h.week_key .. ':cogs:oss', campHold)
    end
    if holdMicros > 0 then
      hinc(KEYS[1], 'spent:model:' .. h.period_key .. ':' .. h.model, holdMicros)
    end
    remove_conc_member(KEYS[5], ep, id)
  elseif h.funding == 'all_models_bundle' then
    local holdMicros = h.hold_micros or 0
    hdec_floor(KEYS[1], 'held:pool:frontier:' .. h.period_key, holdMicros)
    hdec_floor(KEYS[1], 'held:week:' .. h.week_key .. ':pool:frontier', holdMicros)
    hdec_floor(KEYS[1], 'held:frontier_model:' .. h.period_key .. ':' .. h.model, holdMicros)
    if holdMicros > 0 then
      hinc(KEYS[1], 'spent:pool:frontier:' .. h.period_key, holdMicros)
      hinc(KEYS[1], 'spent:week:' .. h.week_key .. ':pool:frontier', holdMicros)
      hinc(KEYS[1], 'spent:frontier_model:' .. h.period_key .. ':' .. h.model, holdMicros)
    end
    remove_conc_member(KEYS[5], ep, id)
  elseif h.funding == 'paid_wallet' then
    local holdMicros = h.hold_micros or 0
    hdec_floor(KEYS[1], 'wallet_held', holdMicros)
    local bal = hnum(KEYS[1], 'wallet_balance')
    local debit = math.min(bal, holdMicros)
    if debit > 0 then
      redis.call('HSET', KEYS[1], 'wallet_balance', string.format('%d', bal - debit))
    end
    remove_conc_member(KEYS[5], ep, id)
  elseif h.funding == 'slow_lane_fallback' then
    local slowHold = h.slow_cogs_hold or 0
    hdec_floor(KEYS[1], 'held:week:' .. h.week_key .. ':slow_cogs:oss', slowHold)
    if slowHold > 0 then
      hinc(KEYS[1], 'spent:week:' .. h.week_key .. ':slow_cogs:oss', slowHold)
    end
    remove_conc_member(KEYS[9], ep, id)
  end
  hinc(KEYS[1], 'expired_unsettled', 1)
  redis.call('HDEL', KEYS[2], id)
  redis.call('ZREM', KEYS[3], id)
end
local function sweep_expired_seat_holds(nowMs)
  for _ = 1, 32 do
    local expired = redis.call('ZRANGEBYSCORE', KEYS[3], '-inf', nowMs, 'LIMIT', 0, 64)
    if #expired == 0 then break end
    for _, id in ipairs(expired) do
      local raw = redis.call('HGET', KEYS[2], id)
      if raw then
        expire_seat_hold(id, cjson.decode(raw))
      else
        redis.call('ZREM', KEYS[3], id)
      end
    end
  end
end
`

var bundleSeatReserveScript = redis.NewScript(bundleSeatLuaCommon + `
local spec = cjson.decode(ARGV[1])
local nonce = ARGV[2]
local epoch = spec.is_promo and 'promo' or 'paid'
local _, nowMs = redis_now_sec_ms()
local holdExpMs = nowMs + (spec.hold_ttl_ms or 360000)
local leaseExpMs = nowMs + (spec.lease_ttl_ms or 360000)

-- 1. Sweep expired holds, expired terminal markers, expired 5h entries,
--    expired concurrency leases & slow RPM BEFORE replay checks!
sweep_expired_seat_holds(nowMs)
sweep_expired_terminals(KEYS[4], KEYS[10], nowMs)
sweep_win5h(nowMs, spec.win5h_ms)
redis.call('ZREMRANGEBYSCORE', KEYS[5], '-inf', nowMs)
redis.call('ZREMRANGEBYSCORE', KEYS[9], '-inf', nowMs)
redis.call('ZREMRANGEBYSCORE', KEYS[8], '-inf', nowMs - spec.slow_rpm_ms)

-- 2. Terminal check (strict idempotency; never re-admit completed nonce).
if redis.call('HEXISTS', KEYS[4], nonce) == 1 then
  return {'terminal', '', 0, 0, 0, 0, 0, 0}
end

-- 3. Active hold replay check (after sweeping expired holds).
local existingRaw = redis.call('HGET', KEYS[2], nonce)
if existingRaw then
  local eh = cjson.decode(existingRaw)
  if eh.model ~= spec.model or eh.week_key ~= spec.week_key or eh.day_key ~= spec.day_key or eh.period_key ~= spec.period_key then
    return redis.error_reply('conflicting bundle reservation')
  end
  return {'replayed:' .. eh.funding, eh.funding, eh.pool_hold or 0, eh.hold_micros or 0, eh.campaign_hold or 0, 0, 0, eh.max_out or 0}
end

local denialStatus = 'monthly_cap_exhausted'
local denialAvail = 0
local denialReq = 0

local function recordDenial(st, av, rq)
  if denialStatus == 'monthly_cap_exhausted' and denialReq == 0 then
    denialStatus, denialAvail, denialReq = st, av, rq
  end
end

-- 4. Lane 1: oss_bundle — ONE normalized shared weighted pool per seat!
--    Every cap <= 0 fails closed unless the explicit *_uncapped=1 flag is set.
if spec.try_oss then
  local ossOK = true

  -- Strict epoch-scoped concurrency lease (never uncapped; <= 0 fails closed).
  if (spec.oss_conc or 0) <= 0 then
    return {'concurrency_exceeded', '', 0, 0, 0, 0, 1, 0}
  end
  if epoch_conc_count(KEYS[5], epoch) >= spec.oss_conc then
    return {'concurrency_exceeded', '', 0, 0, 0, 0, 1, 0}
  end

  if spec.is_taste then
    -- Taste tier: request-capped (daily + 5h request caps; 0 fails closed unless uncapped).
    if (spec.oss_daily_reqs or 0) <= 0 then
      if spec.oss_daily_reqs_uncapped ~= 1 then
        ossOK = false
        recordDenial('daily_requests_exhausted', 0, 1)
      end
    else
      local dreqs = hnum(KEYS[1], 'req_day:' .. spec.day_key .. ':count')
      if dreqs + 1 > spec.oss_daily_reqs then
        ossOK = false
        recordDenial('daily_requests_exhausted', math.max(0, spec.oss_daily_reqs - dreqs), 1)
      end
    end
    if ossOK then
      if (spec.oss_win5h_reqs or 0) <= 0 then
        if spec.oss_win5h_reqs_uncapped ~= 1 then
          ossOK = false
          recordDenial('window_5h_exhausted', 0, 1)
        end
      else
        local wreqs = hnum(KEYS[1], 'win5h_reqs:oss:' .. epoch)
        if wreqs + 1 > spec.oss_win5h_reqs then
          ossOK = false
          recordDenial('window_5h_exhausted', math.max(0, spec.oss_win5h_reqs - wreqs), 1)
        end
      end
    end
  else
    -- Pool-capped OSS tier: ONE normalized shared OSS pool (100% = 1e9 units).
    -- Monthly shared pool cap (never uncapped; <= 0 fails closed).
    if (spec.oss_pool_monthly_cap or 0) <= 0 then
      ossOK = false
      recordDenial('monthly_cap_exhausted', 0, spec.oss_pool_hold)
    end
    -- Optional daily/5h request limits when configured.
    if ossOK and (spec.oss_daily_reqs or 0) > 0 then
      local dreqs = hnum(KEYS[1], 'req_day:' .. spec.day_key .. ':count')
      if dreqs + 1 > spec.oss_daily_reqs then
        ossOK = false
        recordDenial('daily_requests_exhausted', math.max(0, spec.oss_daily_reqs - dreqs), 1)
      end
    end
    if ossOK and (spec.oss_win5h_reqs or 0) > 0 then
      local wreqs = hnum(KEYS[1], 'win5h_reqs:oss:' .. epoch)
      if wreqs + 1 > spec.oss_win5h_reqs then
        ossOK = false
        recordDenial('window_5h_exhausted', math.max(0, spec.oss_win5h_reqs - wreqs), 1)
      end
    end
    -- Rolling 5h shared pool cap (0 fails closed unless oss_win5h_uncapped == 1!).
    if ossOK then
      if (spec.oss_pool_win5h_cap or 0) <= 0 then
        if spec.oss_win5h_uncapped ~= 1 then
          ossOK = false
          recordDenial('window_5h_exhausted', 0, spec.oss_pool_hold)
        end
      else
        local w5 = hnum(KEYS[1], 'win5h_pool:oss:' .. epoch)
        if w5 + spec.oss_pool_hold > spec.oss_pool_win5h_cap then
          ossOK = false
          recordDenial('window_5h_exhausted', math.max(0, spec.oss_pool_win5h_cap - w5), spec.oss_pool_hold)
        end
      end
    end
    -- Weekly non-carryover shared pool cap (0 fails closed unless oss_weekly_uncapped == 1!).
    if ossOK then
      if (spec.oss_pool_weekly_cap or 0) <= 0 then
        if spec.oss_weekly_uncapped ~= 1 then
          ossOK = false
          recordDenial('window_weekly_exhausted', 0, spec.oss_pool_hold)
        end
      else
        local wkUsed = hnum(KEYS[1], 'spent:week:' .. spec.week_key .. ':pool:oss') + hnum(KEYS[1], 'held:week:' .. spec.week_key .. ':pool:oss')
        if wkUsed + spec.oss_pool_hold > spec.oss_pool_weekly_cap then
          ossOK = false
          recordDenial('window_weekly_exhausted', math.max(0, spec.oss_pool_weekly_cap - wkUsed), spec.oss_pool_hold)
        end
      end
    end
    -- Per-seat weekly wholesale COGS cap (unweighted USD micros; 0 fails closed unless oss_weekly_cogs_uncapped == 1!).
    if ossOK then
      if (spec.oss_weekly_cogs_cap or 0) <= 0 then
        if spec.oss_weekly_cogs_uncapped ~= 1 then
          ossOK = false
          recordDenial('window_weekly_exhausted', 0, spec.campaign_hold)
        end
      else
        local cogsUsed = hnum(KEYS[1], 'spent:week:' .. spec.week_key .. ':cogs:oss') + hnum(KEYS[1], 'held:week:' .. spec.week_key .. ':cogs:oss')
        if cogsUsed + spec.campaign_hold > spec.oss_weekly_cogs_cap then
          ossOK = false
          recordDenial('window_weekly_exhausted', math.max(0, spec.oss_weekly_cogs_cap - cogsUsed), spec.campaign_hold)
        end
      end
    end
    -- Monthly shared OSS pool cap (scoped by <YYYY-MM>:<epoch>).
    if ossOK then
      local moUsed = hnum(KEYS[1], 'spent:pool:oss:' .. spec.period_key) + hnum(KEYS[1], 'held:pool:oss:' .. spec.period_key)
      if moUsed + spec.oss_pool_hold > spec.oss_pool_monthly_cap then
        ossOK = false
        recordDenial('monthly_cap_exhausted', math.max(0, spec.oss_pool_monthly_cap - moUsed), spec.oss_pool_hold)
      end
    end
  end

  if ossOK then
    hinc(KEYS[1], 'held:pool:oss:' .. spec.period_key, spec.oss_pool_hold)
    hinc(KEYS[1], 'held:week:' .. spec.week_key .. ':pool:oss', spec.oss_pool_hold)
    hinc(KEYS[1], 'held:week:' .. spec.week_key .. ':cogs:oss', spec.campaign_hold)
    hinc(KEYS[1], 'held:model:' .. spec.period_key .. ':' .. spec.model, spec.oss_hold_micros)
    hinc(KEYS[1], 'req_day:' .. spec.day_key .. ':count', 1)
    hinc(KEYS[1], 'win5h_pool:oss:' .. epoch, spec.oss_pool_hold)
    hinc(KEYS[1], 'win5h_reqs:oss:' .. epoch, 1)
    redis.call('ZADD', KEYS[6], nowMs, nonce)
    redis.call('HSET', KEYS[7], nonce, cjson.encode({scope = 'oss', epoch = epoch, units = spec.oss_pool_hold, reqs = 1}))
    redis.call('ZADD', KEYS[5], leaseExpMs, epoch_conc_member(epoch, nonce))
    local holdRec = cjson.encode({
      funding = 'oss_bundle',
      epoch = epoch,
      model = spec.model,
      surface = spec.surface or 'api',
      period_key = spec.period_key,
      week_key = spec.week_key,
      day_key = spec.day_key,
      pool_hold = spec.oss_pool_hold,
      hold_micros = spec.oss_hold_micros,
      campaign_hold = spec.campaign_hold,
      monthly_cap = spec.oss_pool_monthly_cap or 0,
      weekly_cap = spec.oss_pool_weekly_cap or 0,
      win5h_cap = spec.oss_pool_win5h_cap or 0,
      weekly_cogs_cap = spec.oss_weekly_cogs_cap or 0,
      is_promo = spec.is_promo,
      is_taste = spec.is_taste,
      had_global_hold = spec.had_global_hold,
      req_counted = 1,
      win_scope = 'oss',
      max_out = 0
    })
    redis.call('HSET', KEYS[2], nonce, holdRec)
    redis.call('ZADD', KEYS[3], holdExpMs, nonce)
    return {'ok', 'oss_bundle', spec.oss_pool_hold, spec.oss_hold_micros, spec.campaign_hold, 0, 0, 0}
  end
end

-- 5. Lane 2: all_models_bundle (Frontier pool, period-scoped).
if spec.try_all_models then
  local amOK = true
  if (spec.all_models_conc or 0) <= 0 then
    return {'concurrency_exceeded', '', 0, 0, 0, 0, 1, 0}
  end
  if epoch_conc_count(KEYS[5], epoch) >= spec.all_models_conc then
    return {'concurrency_exceeded', '', 0, 0, 0, 0, 1, 0}
  end
  if (spec.all_monthly_cap or 0) <= 0 then
    amOK = false
    recordDenial('monthly_cap_exhausted', 0, spec.all_models_hold)
  end
  if amOK then
    if (spec.all_win5h_cap or 0) <= 0 then
      if spec.all_win5h_uncapped ~= 1 then
        amOK = false
        recordDenial('window_5h_exhausted', 0, spec.all_models_hold)
      end
    else
      local w5 = hnum(KEYS[1], 'win5h_micros:frontier:' .. epoch)
      if w5 + spec.all_models_hold > spec.all_win5h_cap then
        amOK = false
        recordDenial('window_5h_exhausted', math.max(0, spec.all_win5h_cap - w5), spec.all_models_hold)
      end
    end
  end
  if amOK then
    if (spec.all_weekly_cap or 0) <= 0 then
      if spec.all_weekly_uncapped ~= 1 then
        amOK = false
        recordDenial('window_weekly_exhausted', 0, spec.all_models_hold)
      end
    else
      local wk = hnum(KEYS[1], 'spent:week:' .. spec.week_key .. ':pool:frontier') + hnum(KEYS[1], 'held:week:' .. spec.week_key .. ':pool:frontier')
      if wk + spec.all_models_hold > spec.all_weekly_cap then
        amOK = false
        recordDenial('window_weekly_exhausted', math.max(0, spec.all_weekly_cap - wk), spec.all_models_hold)
      end
    end
  end
  if amOK then
    local mo = hnum(KEYS[1], 'spent:pool:frontier:' .. spec.period_key) + hnum(KEYS[1], 'held:pool:frontier:' .. spec.period_key)
    if mo + spec.all_models_hold > spec.all_monthly_cap then
      amOK = false
      recordDenial('monthly_cap_exhausted', math.max(0, spec.all_monthly_cap - mo), spec.all_models_hold)
    end
  end
  if amOK then
    hinc(KEYS[1], 'held:pool:frontier:' .. spec.period_key, spec.all_models_hold)
    hinc(KEYS[1], 'held:week:' .. spec.week_key .. ':pool:frontier', spec.all_models_hold)
    hinc(KEYS[1], 'held:frontier_model:' .. spec.period_key .. ':' .. spec.model, spec.all_models_hold)
    hinc(KEYS[1], 'req_day:' .. spec.day_key .. ':count', 1)
    hinc(KEYS[1], 'win5h_micros:frontier:' .. epoch, spec.all_models_hold)
    hinc(KEYS[1], 'win5h_reqs:frontier:' .. epoch, 1)
    redis.call('ZADD', KEYS[6], nowMs, nonce)
    redis.call('HSET', KEYS[7], nonce, cjson.encode({scope = 'frontier', epoch = epoch, micros = spec.all_models_hold, reqs = 1}))
    redis.call('ZADD', KEYS[5], leaseExpMs, epoch_conc_member(epoch, nonce))
    local holdRec = cjson.encode({
      funding = 'all_models_bundle',
      epoch = epoch,
      model = spec.model,
      surface = spec.surface or 'api',
      period_key = spec.period_key,
      week_key = spec.week_key,
      day_key = spec.day_key,
      pool_hold = 0,
      hold_micros = spec.all_models_hold,
      campaign_hold = 0,
      monthly_cap = spec.all_monthly_cap or 0,
      weekly_cap = spec.all_weekly_cap or 0,
      win5h_cap = spec.all_win5h_cap or 0,
      is_promo = false,
      is_taste = false,
      had_global_hold = false,
      req_counted = 1,
      win_scope = 'frontier',
      max_out = 0
    })
    redis.call('HSET', KEYS[2], nonce, holdRec)
    redis.call('ZADD', KEYS[3], holdExpMs, nonce)
    return {'ok', 'all_models_bundle', 0, spec.all_models_hold, 0, 0, 0, 0}
  end
end

-- 6. Lane 3: paid_wallet (opt-in ONLY; strict zero negative debt invariant).
if spec.allow_wallet then
  if (spec.wallet_conc or 0) <= 0 or epoch_conc_count(KEYS[5], epoch) >= spec.wallet_conc then
    return {'concurrency_exceeded', '', 0, 0, 0, 0, 1, 0}
  end
  local bal = hnum(KEYS[1], 'wallet_balance')
  local held = hnum(KEYS[1], 'wallet_held')
  local avail = bal - held
  if spec.wallet_hold > 0 and avail >= spec.wallet_hold and bal >= spec.wallet_hold then
    hinc(KEYS[1], 'wallet_held', spec.wallet_hold)
    redis.call('ZADD', KEYS[5], leaseExpMs, epoch_conc_member(epoch, nonce))
    local holdRec = cjson.encode({
      funding = 'paid_wallet',
      epoch = epoch,
      model = spec.model,
      surface = spec.surface or 'api',
      period_key = spec.period_key,
      week_key = spec.week_key,
      day_key = spec.day_key,
      pool_hold = 0,
      hold_micros = spec.wallet_hold,
      campaign_hold = 0,
      is_promo = false,
      is_taste = false,
      had_global_hold = false,
      req_counted = 0,
      win_scope = '',
      max_out = 0
    })
    redis.call('HSET', KEYS[2], nonce, holdRec)
    redis.call('ZADD', KEYS[3], holdExpMs, nonce)
    return {'ok', 'paid_wallet', 0, spec.wallet_hold, 0, avail - spec.wallet_hold, spec.wallet_hold, 0}
  else
    denialStatus, denialAvail, denialReq = 'wallet_exhausted', math.max(0, avail), spec.wallet_hold
  end
end

-- 7. Lane 4: slow_lane_fallback (interactive non-taste tiers only: 1 conc, 15 RPM, max 2048 out, weekly COGS cap).
if spec.allow_slow_lane and not spec.is_taste then
  local sConc = epoch_conc_count(KEYS[9], epoch)
  local sRPM = redis.call('ZCARD', KEYS[8])
  if sConc < spec.slow_conc and sRPM < spec.slow_rpm then
    local slowCampHold = spec.campaign_hold or 0
    local slowCap = spec.slow_weekly_cap or 0
    if slowCap <= 0 then
      if spec.slow_weekly_uncapped ~= 1 then
        return {'window_weekly_exhausted', '', 0, 0, 0, 0, slowCampHold, spec.slow_max_out}
      end
    else
      local slowUsed = hnum(KEYS[1], 'spent:week:' .. spec.week_key .. ':slow_cogs:oss') + hnum(KEYS[1], 'held:week:' .. spec.week_key .. ':slow_cogs:oss')
      if slowUsed + slowCampHold > slowCap then
        return {'window_weekly_exhausted', '', 0, 0, 0, math.max(0, slowCap - slowUsed), slowCampHold, spec.slow_max_out}
      end
    end
    local keepGlobal = false
    if spec.is_promo and spec.had_global_hold then
      keepGlobal = true
    end
    hinc(KEYS[1], 'held:week:' .. spec.week_key .. ':slow_cogs:oss', slowCampHold)
    redis.call('ZADD', KEYS[9], leaseExpMs, epoch_conc_member(epoch, nonce))
    redis.call('ZADD', KEYS[8], nowMs, nonce)
    local holdRec = cjson.encode({
      funding = 'slow_lane_fallback',
      epoch = epoch,
      model = spec.model,
      surface = spec.surface or 'api',
      period_key = spec.period_key,
      week_key = spec.week_key,
      day_key = spec.day_key,
      pool_hold = 0,
      hold_micros = 0,
      campaign_hold = slowCampHold,
      slow_cogs_hold = slowCampHold,
      slow_weekly_cap = slowCap,
      is_promo = spec.is_promo,
      is_taste = false,
      had_global_hold = keepGlobal,
      req_counted = 0,
      win_scope = '',
      max_out = spec.slow_max_out
    })
    redis.call('HSET', KEYS[2], nonce, holdRec)
    redis.call('ZADD', KEYS[3], holdExpMs, nonce)
    return {'ok', 'slow_lane_fallback', 0, 0, slowCampHold, 0, 0, spec.slow_max_out}
  else
    return {'slow_lane_rate_limited', '', 0, 0, 0, 0, 1, spec.slow_max_out}
  end
end

return {denialStatus, '', 0, 0, 0, denialAvail, denialReq, 0}
`)

var bundleSeatCompleteScript = redis.NewScript(bundleSeatLuaCommon + `
local nonce = ARGV[1]
local actualPoolUnits = tonumber(ARGV[2]) or 0
local actualBundle = tonumber(ARGV[3]) or 0
local actualCampaign = tonumber(ARGV[4]) or 0
local actualWallet = tonumber(ARGV[5]) or 0
local voidReq = tonumber(ARGV[6]) or 0
local surfaceArg = ARGV[7] or ''
local termTTLMs = tonumber(ARGV[8]) or 604800000
local _, nowMs = redis_now_sec_ms()

sweep_expired_terminals(KEYS[4], KEYS[10], nowMs)

local prevRaw = redis.call('HGET', KEYS[4], nonce)
if prevRaw then
  local prev = cjson.decode(prevRaw)
  if prev.au ~= actualPoolUnits or prev.ab ~= actualBundle or prev.ac ~= actualCampaign or prev.aw ~= actualWallet or prev.vr ~= voidReq then
    return redis.error_reply('conflicting bundle terminal')
  end
  return {prev.funding, prev.su or 0, prev.ru or 0, prev.settled or 0, prev.refunded or 0, 1, prev.overshot or 0, prev.hg or 0}
end

local holdRaw = redis.call('HGET', KEYS[2], nonce)
if not holdRaw then
  return redis.error_reply('unknown bundle reservation')
end
local h = cjson.decode(holdRaw)
local ep = h.epoch or (h.is_promo and 'promo' or 'paid')

local settledUnits = 0
local refundedUnits = 0
local settled = 0
local refunded = 0
local overshot = 0
local hadGlobal = 0
if h.had_global_hold then hadGlobal = 1 end

if h.funding == 'oss_bundle' then
  local poolHold = h.pool_hold or 0
  local holdMicros = h.hold_micros or 0
  local campHold = h.campaign_hold or 0
  hdec_floor(KEYS[1], 'held:pool:oss:' .. h.period_key, poolHold)
  hdec_floor(KEYS[1], 'held:week:' .. h.week_key .. ':pool:oss', poolHold)
  hdec_floor(KEYS[1], 'held:week:' .. h.week_key .. ':cogs:oss', campHold)
  hdec_floor(KEYS[1], 'held:model:' .. h.period_key .. ':' .. h.model, holdMicros)

  if voidReq == 0 then
    hinc(KEYS[1], 'spent:pool:oss:' .. h.period_key, actualPoolUnits)
    hinc(KEYS[1], 'spent:week:' .. h.week_key .. ':pool:oss', actualPoolUnits)
    hinc(KEYS[1], 'spent:week:' .. h.week_key .. ':cogs:oss', actualCampaign)
    hinc(KEYS[1], 'spent:model:' .. h.period_key .. ':' .. h.model, actualBundle)
  end

  -- Settlement cap check: detect hold overshoot OR cap overshoot cleanly.
  if actualPoolUnits > poolHold then
    overshot = 1
  end
  if (h.monthly_cap or 0) > 0 then
    local moTot = hnum(KEYS[1], 'spent:pool:oss:' .. h.period_key) + hnum(KEYS[1], 'held:pool:oss:' .. h.period_key)
    if moTot > h.monthly_cap then overshot = 1 end
  end
  if (h.weekly_cap or 0) > 0 then
    local wkTot = hnum(KEYS[1], 'spent:week:' .. h.week_key .. ':pool:oss') + hnum(KEYS[1], 'held:week:' .. h.week_key .. ':pool:oss')
    if wkTot > h.weekly_cap then overshot = 1 end
  end
  if (h.weekly_cogs_cap or 0) > 0 then
    local cogsTot = hnum(KEYS[1], 'spent:week:' .. h.week_key .. ':cogs:oss') + hnum(KEYS[1], 'held:week:' .. h.week_key .. ':cogs:oss')
    if cogsTot > h.weekly_cogs_cap then overshot = 1 end
  end

  if voidReq == 1 and h.req_counted == 1 then
    hdec_floor(KEYS[1], 'req_day:' .. h.day_key .. ':count', 1)
  end
  local wraw = redis.call('HGET', KEYS[7], nonce)
  if wraw then
    local wrec = cjson.decode(wraw)
    local wep = wrec.epoch or ep
    if voidReq == 1 and actualPoolUnits == 0 and actualBundle == 0 then
      hdec_floor(KEYS[1], 'win5h_pool:oss:' .. wep, wrec.units or 0)
      hdec_floor(KEYS[1], 'win5h_reqs:oss:' .. wep, wrec.reqs or 0)
      redis.call('HDEL', KEYS[7], nonce)
      redis.call('ZREM', KEYS[6], nonce)
    else
      local diff = actualPoolUnits - (wrec.units or 0)
      if diff < 0 then
        hdec_floor(KEYS[1], 'win5h_pool:oss:' .. wep, -diff)
      elseif diff > 0 then
        hinc(KEYS[1], 'win5h_pool:oss:' .. wep, diff)
      end
      wrec.units = actualPoolUnits
      redis.call('HSET', KEYS[7], nonce, cjson.encode(wrec))
    end
  end
  remove_conc_member(KEYS[5], ep, nonce)
  if voidReq == 0 then
    settledUnits = actualPoolUnits
    settled = actualBundle
  end
  if poolHold > settledUnits then refundedUnits = poolHold - settledUnits end
  if holdMicros > settled then refunded = holdMicros - settled end

elseif h.funding == 'all_models_bundle' then
  local holdMicros = h.hold_micros or 0
  hdec_floor(KEYS[1], 'held:pool:frontier:' .. h.period_key, holdMicros)
  hdec_floor(KEYS[1], 'held:week:' .. h.week_key .. ':pool:frontier', holdMicros)
  hdec_floor(KEYS[1], 'held:frontier_model:' .. h.period_key .. ':' .. h.model, holdMicros)
  if voidReq == 0 then
    hinc(KEYS[1], 'spent:pool:frontier:' .. h.period_key, actualBundle)
    hinc(KEYS[1], 'spent:week:' .. h.week_key .. ':pool:frontier', actualBundle)
    hinc(KEYS[1], 'spent:frontier_model:' .. h.period_key .. ':' .. h.model, actualBundle)
  end
  if actualBundle > holdMicros then overshot = 1 end
  if (h.monthly_cap or 0) > 0 then
    local moTot = hnum(KEYS[1], 'spent:pool:frontier:' .. h.period_key) + hnum(KEYS[1], 'held:pool:frontier:' .. h.period_key)
    if moTot > h.monthly_cap then overshot = 1 end
  end
  if voidReq == 1 and h.req_counted == 1 then
    hdec_floor(KEYS[1], 'req_day:' .. h.day_key .. ':count', 1)
  end
  local wraw = redis.call('HGET', KEYS[7], nonce)
  if wraw then
    local wrec = cjson.decode(wraw)
    local wep = wrec.epoch or ep
    if voidReq == 1 and actualBundle == 0 then
      hdec_floor(KEYS[1], 'win5h_micros:frontier:' .. wep, wrec.micros or 0)
      hdec_floor(KEYS[1], 'win5h_reqs:frontier:' .. wep, wrec.reqs or 0)
      redis.call('HDEL', KEYS[7], nonce)
      redis.call('ZREM', KEYS[6], nonce)
    else
      local diff = actualBundle - (wrec.micros or 0)
      if diff < 0 then
        hdec_floor(KEYS[1], 'win5h_micros:frontier:' .. wep, -diff)
      elseif diff > 0 then
        hinc(KEYS[1], 'win5h_micros:frontier:' .. wep, diff)
      end
      wrec.micros = actualBundle
      redis.call('HSET', KEYS[7], nonce, cjson.encode(wrec))
    end
  end
  remove_conc_member(KEYS[5], ep, nonce)
  if voidReq == 0 then settled = actualBundle end
  if holdMicros > settled then refunded = holdMicros - settled end

elseif h.funding == 'paid_wallet' then
  -- Zero negative debt invariant: wallet_balance never drops below 0.
  local holdMicros = h.hold_micros or 0
  hdec_floor(KEYS[1], 'wallet_held', holdMicros)
  local bal = hnum(KEYS[1], 'wallet_balance')
  local debit = 0
  if voidReq == 0 then
    debit = actualWallet
    if debit > bal then
      debit = bal
      overshot = 1
    end
    if debit > 0 then
      redis.call('HSET', KEYS[1], 'wallet_balance', string.format('%d', bal - debit))
    end
  end
  remove_conc_member(KEYS[5], ep, nonce)
  settled = debit
  if holdMicros > debit then refunded = holdMicros - debit end
  if actualWallet > holdMicros then overshot = 1 end

elseif h.funding == 'slow_lane_fallback' then
  local slowHold = h.slow_cogs_hold or 0
  hdec_floor(KEYS[1], 'held:week:' .. h.week_key .. ':slow_cogs:oss', slowHold)
  if voidReq == 0 and actualCampaign > 0 then
    hinc(KEYS[1], 'spent:week:' .. h.week_key .. ':slow_cogs:oss', actualCampaign)
    if actualCampaign > slowHold then overshot = 1 end
  end
  if (h.slow_weekly_cap or 0) > 0 then
    local slowTot = hnum(KEYS[1], 'spent:week:' .. h.week_key .. ':slow_cogs:oss') + hnum(KEYS[1], 'held:week:' .. h.week_key .. ':slow_cogs:oss')
    if slowTot > h.slow_weekly_cap then overshot = 1 end
  end
  remove_conc_member(KEYS[9], ep, nonce)
  settled = 0
  refunded = 0
end

if voidReq == 0 then
  local surf = surfaceArg
  if surf == '' then
    surf = h.surface or 'api'
  end
  hinc(KEYS[1], 'reqs:surface:' .. surf, 1)
  if settled > 0 then
    hinc(KEYS[1], 'spent:surface:' .. surf, settled)
  end
end

if overshot == 1 then
  redis.call('HINCRBY', KEYS[1], 'overshot', 1)
end

redis.call('HDEL', KEYS[2], nonce)
redis.call('ZREM', KEYS[3], nonce)
redis.call('HSET', KEYS[4], nonce, cjson.encode({
  funding = h.funding,
  su = settledUnits,
  ru = refundedUnits,
  settled = settled,
  refunded = refunded,
  overshot = overshot,
  hg = hadGlobal,
  au = actualPoolUnits,
  ab = actualBundle,
  ac = actualCampaign,
  aw = actualWallet,
  vr = voidReq
}))
redis.call('ZADD', KEYS[10], nowMs + termTTLMs, nonce)
redis.call('PEXPIRE', KEYS[4], termTTLMs * 2)
redis.call('PEXPIRE', KEYS[10], termTTLMs * 2)

return {h.funding, settledUnits, refundedUnits, settled, refunded, 0, overshot, hadGlobal}
`)

var bundleSeatUsageSnapshotScript = redis.NewScript(bundleSeatLuaCommon + `
local win5hMs = tonumber(ARGV[1])
local slowRpmMs = tonumber(ARGV[2])
local winScope = ARGV[3] or ''
local queryEpoch = ARGV[4] or 'paid'
local _, nowMs = redis_now_sec_ms()

-- Prune expired holds, terminal markers, 5h entries, concurrency leases, and slow RPM BEFORE reading.
sweep_expired_seat_holds(nowMs)
sweep_expired_terminals(KEYS[4], KEYS[10], nowMs)
sweep_win5h(nowMs, win5hMs)
redis.call('ZREMRANGEBYSCORE', KEYS[5], '-inf', nowMs)
redis.call('ZREMRANGEBYSCORE', KEYS[9], '-inf', nowMs)
redis.call('ZREMRANGEBYSCORE', KEYS[8], '-inf', nowMs - slowRpmMs)

local oldestMs = 0
local offset = 0
for _ = 1, 64 do
  local batch = redis.call('ZRANGE', KEYS[6], offset, offset + 63, 'WITHSCORES')
  if #batch == 0 then break end
  for i = 1, #batch, 2 do
    local id = batch[i]
    local score = tonumber(batch[i + 1]) or 0
    local raw = redis.call('HGET', KEYS[7], id)
    if raw then
      local rec = cjson.decode(raw)
      local recEp = rec.epoch or 'paid'
      if recEp == queryEpoch and (winScope == '' or rec.scope == winScope) then
        oldestMs = score
        break
      end
    end
  end
  if oldestMs > 0 or #batch < 128 then break end
  offset = offset + 64
end

local stateArr = redis.call('HGETALL', KEYS[1])
local pConc = epoch_conc_count(KEYS[5], queryEpoch)
local sConc = epoch_conc_count(KEYS[9], queryEpoch)
local sRPM = redis.call('ZCARD', KEYS[8])

return {stateArr, pConc, sConc, sRPM, string.format('%.0f', oldestMs), string.format('%.0f', nowMs)}
`)
