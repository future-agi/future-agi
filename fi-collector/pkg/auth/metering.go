package auth

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

const planLookupTimeout = 2 * time.Second

var checkQuotaLua = `
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local amount = tonumber(ARGV[2]) or 1
local current = tonumber(redis.call('GET', key) or '0')
if limit < 0 then return current end
if (current + amount) > limit then return -1 end
return current
`

// checkQuota runs checkQuotaLua by its SHA and sends the script again when
// Redis answers NOSCRIPT: a restarted Redis has lost every loaded script.
var checkQuota = redis.NewScript(checkQuotaLua)

var freeTierAllowances = map[string]int64{
	"tracing_events":    50_000,
	"storage":           50 * 1024 * 1024 * 1024,
	"observe_ingest_gb": 1_000_000_000, // Developer 1 GB/month cap
}

var hardCapPlans = map[string]bool{
	"free":      true,
	"developer": true,
}

var eventTypeToDimension = map[string]string{
	"tracing_event":        "tracing_events",
	"observe_add":          "storage",
	"observe_ingest_bytes": "observe_ingest_gb",
	"observe_ingest_gb":    "observe_ingest_gb",
}

// CheckResult holds the outcome of a quota check.
type CheckResult struct {
	Allowed   bool
	Reason    string
	ErrorCode string
	Dimension string
	// Unavailable: the quota backend did not answer, so the action is not
	// allowed. The caller asks for a retry instead of reporting a used-up quota.
	Unavailable bool
}

// quotaUnavailable is the result when the quota backend cannot answer. The
// action is never admitted unchecked.
func quotaUnavailable(dimension string) CheckResult {
	return CheckResult{
		Allowed:     false,
		Unavailable: true,
		ErrorCode:   "QUOTA_UNAVAILABLE",
		Reason:      "quota check temporarily unavailable",
		Dimension:   dimension,
	}
}

// Metering enforces pre-check quota limits before ingestion.
type Metering struct {
	rdb                *redis.Client
	pg                 *pgxpool.Pool
	log                *slog.Logger
	allowanceOverrides map[string]int64
}

// NewMetering creates a metering instance. Returns nil if rdb is nil.
func NewMetering(rdb *redis.Client, pgRead *pgxpool.Pool, log *slog.Logger) *Metering {
	if rdb == nil {
		return nil
	}

	// Loaded up front so the first check takes one round trip; a check loads
	// it itself when Redis does not have it (down now, or restarted later).
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := checkQuota.Load(ctx, rdb).Err(); err != nil {
		log.Warn("metering lua script load failed, the first quota check loads it", "err", err)
	}

	return &Metering{rdb: rdb, pg: pgRead, log: log, allowanceOverrides: loadEnvAllowanceOverrides()}
}

// CheckUsage checks if an org can perform a billable action. A nil Metering
// (no Redis configured) and an unknown event type allow it. When the quota
// backend cannot answer (the org's plan cannot be read from the Redis cache or
// PostgreSQL, or the quota script or the pause flag read fails), the action is
// refused with Unavailable set, until the backend answers again.
func (m *Metering) CheckUsage(ctx context.Context, orgID, eventType string, amount int64) CheckResult {
	if m == nil {
		return CheckResult{Allowed: true}
	}

	dimension, ok := eventTypeToDimension[eventType]
	if !ok {
		m.log.Warn("unknown event type in check_usage", "event_type", eventType)
		return CheckResult{Allowed: true}
	}

	plan, err := m.getCachedPlan(ctx, orgID)
	if err != nil {
		m.log.Warn("plan lookup failed, refusing", "err", err, "org", orgID)
		return quotaUnavailable(dimension)
	}

	if hardCapPlans[plan] {
		// Honor explicit per-org quota overrides (including strict 0), canonical
		// PlanEntitlement limits, and non-expiring lifetime counters when present.
		qMetaCtx, qMetaCancel := context.WithTimeout(ctx, redisRequestTimeout)
		metaPipe := m.rdb.Pipeline()
		quotaOverrideCmd := metaPipe.Get(qMetaCtx, fmt.Sprintf("quota:%s:%s", orgID, dimension))
		lifetimeExistsCmd := metaPipe.Exists(qMetaCtx, LifetimeUsageKey(orgID, dimension))
		_, metaErr := metaPipe.Exec(qMetaCtx)
		qMetaCancel()
		if metaErr != nil && !errors.Is(metaErr, redis.Nil) {
			m.log.Warn("quota metadata read failed, refusing", "err", metaErr, "org", orgID)
			return quotaUnavailable(dimension)
		}
		overrideRaw, oErr := quotaOverrideCmd.Result()
		allowance, hasAllowance, allowErr := m.resolveHardCapAllowance(
			ctx, orgID, plan, dimension, overrideRaw, oErr == nil && overrideRaw != "",
		)
		if allowErr != nil {
			m.log.Warn("allowance lookup failed, refusing", "err", allowErr, "org", orgID, "dimension", dimension)
			return quotaUnavailable(dimension)
		}
		if hasAllowance && allowance >= 0 {
			now := time.Now().UTC()
			usageKey := ResolveUsageKey(orgID, dimension, now, lifetimeExistsCmd.Val() > 0)

			quotaCtx, cancel := context.WithTimeout(ctx, redisRequestTimeout)
			result, err := checkQuota.Run(quotaCtx, m.rdb, []string{usageKey},
				fmt.Sprintf("%d", allowance),
				fmt.Sprintf("%d", amount),
			).Int64()
			cancel()
			if err != nil {
				m.log.Warn("quota check lua failed, refusing", "err", err, "org", orgID)
				return quotaUnavailable(dimension)
			}
			if result == -1 {
				return CheckResult{
					Allowed:   false,
					ErrorCode: "FREE_TIER_LIMIT",
					Reason:    fmt.Sprintf("Free tier %s limit reached", dimension),
					Dimension: dimension,
				}
			}
		}
	}

	// Check budget pause flags (per-dimension and org-wide total_spend).
	// No key (redis.Nil) means not paused; any other error leaves the flag
	// unknown, so the action is refused (fail closed).
	for _, pauseDim := range []string{dimension, "total_spend"} {
		pauseKey := fmt.Sprintf("pause:%s:%s", orgID, pauseDim)
		pauseCtx, cancel := context.WithTimeout(ctx, redisRequestTimeout)
		paused, err := m.rdb.Get(pauseCtx, pauseKey).Result()
		cancel()
		if err != nil && !errors.Is(err, redis.Nil) {
			m.log.Warn("budget pause check failed, refusing", "err", err, "org", orgID, "pause_dim", pauseDim)
			return quotaUnavailable(dimension)
		}
		if err == nil && paused != "" {
			return CheckResult{
				Allowed:   false,
				ErrorCode: "BUDGET_PAUSED",
				Reason:    fmt.Sprintf("Usage paused — budget limit set for %s", pauseDim),
				Dimension: dimension,
			}
		}
	}

	return CheckResult{Allowed: true, Dimension: dimension}
}

// CheckIngest checks pre-ingest quota and budget-pause state against the
// dimension the organization bills and pauses on ("storage" via observe_add
// by default, or "tracing_events" via tracing_event in events mode).
func (m *Metering) CheckIngest(ctx context.Context, orgID string, amount int64) CheckResult {
	if m == nil {
		return CheckResult{Allowed: true}
	}
	if amount <= 0 {
		amount = 1
	}
	mode, err := m.getCachedTracingBillingMode(ctx, orgID)
	if err != nil {
		m.log.Warn("tracing billing mode lookup failed, refusing", "err", err, "org", orgID)
		return quotaUnavailable("storage")
	}
	if mode == "events" {
		return m.CheckUsage(ctx, orgID, "tracing_event", amount)
	}
	return m.CheckUsage(ctx, orgID, "observe_add", amount)
}

// CheckIngestPayload checks post-decode batch size against the organization's
// active tracing billing mode (payloadBytes in storage mode, or traces+spans
// in events mode).
func (m *Metering) CheckIngestPayload(ctx context.Context, orgID string, tracingUnits, payloadBytes int64) CheckResult {
	if m == nil {
		return CheckResult{Allowed: true}
	}
	mode, err := m.getCachedTracingBillingMode(ctx, orgID)
	if err != nil {
		m.log.Warn("tracing billing mode lookup failed, refusing", "err", err, "org", orgID)
		return quotaUnavailable("storage")
	}
	if mode == "events" {
		if tracingUnits <= 0 {
			tracingUnits = 1
		}
		return m.CheckUsage(ctx, orgID, "tracing_event", tracingUnits)
	}
	if payloadBytes <= 0 {
		payloadBytes = 1
	}
	return m.CheckUsage(ctx, orgID, "observe_add", payloadBytes)
}

// CheckIngestBytes enforces the Developer 1 GB/month byte-based admission cap
// against the collector-owned monthly byte counter obsbytes:{org}:{period}
// (and total_spend / dimension budget pause flags) for both storage and events
// tracing modes. Keeping raw bytes on a dedicated key avoids colliding with
// the float GB counter maintained by the billing consumer on
// usage:{org}:observe_ingest_gb:{period}.
func (m *Metering) CheckIngestBytes(ctx context.Context, orgID string, payloadBytes int64) CheckResult {
	if payloadBytes <= 0 {
		return CheckResult{Allowed: true, Dimension: "observe_ingest_gb"}
	}
	return m.CheckUsage(ctx, orgID, "observe_ingest_bytes", payloadBytes)
}

// DecimalBytesPerGB is the decimal gigabyte (10^9 bytes) used to rate
// observe_ingest_gb.
const DecimalBytesPerGB = 1_000_000_000.0

// BytesToGB converts raw payload bytes to decimal gigabytes (1 GB = 10^9 bytes)
// matching Pricing V2 observe_ingest_gb rating (OME-2283).
func BytesToGB(rawBytes int64) float64 {
	if rawBytes <= 0 {
		return 0
	}
	return float64(rawBytes) / DecimalBytesPerGB
}

// getCachedTracingBillingMode resolves the org's tracing billing mode
// ("storage" or "events") from the shared Redis cache, falling back to
// PostgreSQL on a cache miss and defaulting to "storage" (never flipping to
// "events" when UsageEmitter is disabled or no subscription row exists).
func (m *Metering) getCachedTracingBillingMode(ctx context.Context, orgID string) (string, error) {
	cacheKey := fmt.Sprintf("tracing_billing_mode:%s", orgID)

	getCtx, cancel := context.WithTimeout(ctx, redisRequestTimeout)
	cached, err := m.rdb.Get(getCtx, cacheKey).Result()
	cancel()
	if err != nil && !errors.Is(err, redis.Nil) {
		return "", fmt.Errorf("tracing_billing_mode cache read: %w", err)
	}
	if cached != "" {
		if cached == "events" {
			return "events", nil
		}
		return "storage", nil
	}

	if m.pg == nil {
		return "storage", nil
	}

	const q = `SELECT tracing_billing_mode FROM usage_organizationsubscription
		WHERE organization_id = $1 AND deleted = false LIMIT 1`

	var mode string
	pgCtx, pgCancel := context.WithTimeout(ctx, planLookupTimeout)
	err = m.pg.QueryRow(pgCtx, q, orgID).Scan(&mode)
	pgCancel()
	if err != nil {
		if !errors.Is(err, pgx.ErrNoRows) {
			return "", fmt.Errorf("tracing_billing_mode lookup: %w", err)
		}
		mode = "storage"
	} else if mode != "events" {
		mode = "storage"
	}

	setCtx, setCancel := context.WithTimeout(ctx, redisRequestTimeout)
	_ = m.rdb.SetEx(setCtx, cacheKey, mode, tracingBillingModeTTL).Err()
	setCancel()

	return mode, nil
}

// ObserveIngestKey returns the collector-owned monthly Redis byte-counter key
// read by CheckIngestBytes and incremented with INCRBY by UsageEmitter.
// It is intentionally distinct from usage:{org}:observe_ingest_gb:{period},
// which the billing consumer updates in floating-point GB with INCRBYFLOAT.
func ObserveIngestKey(orgID string, at time.Time) string {
	return fmt.Sprintf("obsbytes:%s:%s", orgID, at.UTC().Format("2006-01"))
}

// MonthlyUsageKey returns the UTC monthly Redis counter key shared with Python
// metering and the Go gateway.
func MonthlyUsageKey(orgID, dimension string, at time.Time) string {
	return fmt.Sprintf("usage:%s:%s:%s", orgID, dimension, at.UTC().Format("2006-01"))
}

// LifetimeUsageKey returns the non-expiring Developer lifetime counter key
// written by Cloud EE so UTC month rollover does not restore exhausted signup
// allowances (OME-1595).
func LifetimeUsageKey(orgID, dimension string) string {
	return fmt.Sprintf("usage:%s:%s:lifetime", orgID, dimension)
}

// ResolveUsageKey picks the single authoritative Redis counter key for a quota
// check: the lifetime key when present, otherwise ObserveIngestKey for
// observe_ingest_gb or MonthlyUsageKey for all other dimensions.
func ResolveUsageKey(orgID, dimension string, at time.Time, hasLifetime bool) string {
	if hasLifetime {
		return LifetimeUsageKey(orgID, dimension)
	}
	if dimension == "observe_ingest_gb" {
		return ObserveIngestKey(orgID, at)
	}
	return MonthlyUsageKey(orgID, dimension, at)
}

// getCachedPlan returns the org's billing plan from the Redis cache, reading
// PostgreSQL on a cache miss. An org without a subscription row is on "free".
// A failed read (Redis other than a missing key, or PostgreSQL) returns an
// error and caches nothing, so the next check reads the plan again.
func (m *Metering) getCachedPlan(ctx context.Context, orgID string) (string, error) {
	cacheKey := fmt.Sprintf("plan:%s", orgID)

	getCtx, cancel := context.WithTimeout(ctx, redisRequestTimeout)
	cached, err := m.rdb.Get(getCtx, cacheKey).Result()
	cancel()
	if err != nil && !errors.Is(err, redis.Nil) {
		return "", fmt.Errorf("plan cache read: %w", err)
	}
	if cached != "" {
		return cached, nil
	}

	if m.pg == nil {
		return "free", nil
	}

	const q = `SELECT plan FROM usage_organizationsubscription
		WHERE organization_id = $1 AND deleted = false LIMIT 1`

	var plan string
	pgCtx, pgCancel := context.WithTimeout(ctx, planLookupTimeout)
	err = m.pg.QueryRow(pgCtx, q, orgID).Scan(&plan)
	pgCancel()
	if err != nil {
		if !errors.Is(err, pgx.ErrNoRows) {
			return "", fmt.Errorf("plan lookup: %w", err)
		}
		plan = "free"
	}

	setCtx, setCancel := context.WithTimeout(ctx, redisRequestTimeout)
	_ = m.rdb.SetEx(setCtx, cacheKey, plan, 5*time.Minute).Err()
	setCancel()

	return plan, nil
}
