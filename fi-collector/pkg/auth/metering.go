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
if limit <= 0 then return current end
if (current + amount) > limit then return -1 end
return current
`

// checkQuota runs checkQuotaLua by its SHA and sends the script again when
// Redis answers NOSCRIPT: a restarted Redis has lost every loaded script.
var checkQuota = redis.NewScript(checkQuotaLua)

var freeTierAllowances = map[string]int64{
	"tracing_events": 50_000,
	"storage":        50 * 1024 * 1024 * 1024,
}

var hardCapPlans = map[string]bool{
	"free": true,
}

var eventTypeToDimension = map[string]string{
	"tracing_event": "tracing_events",
	"observe_add":   "storage",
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
	rdb *redis.Client
	pg  *pgxpool.Pool
	log *slog.Logger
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

	return &Metering{rdb: rdb, pg: pgRead, log: log}
}

// CheckUsage checks if an org can perform a billable action. A nil Metering
// (no Redis configured) and an unknown event type allow it. When the quota
// backend cannot answer (the quota script or the pause flag read fails), the
// action is refused with Unavailable set, until the backend answers again.
func (m *Metering) CheckUsage(ctx context.Context, orgID, eventType string, amount int64) CheckResult {
	if m == nil {
		return CheckResult{Allowed: true}
	}

	dimension, ok := eventTypeToDimension[eventType]
	if !ok {
		m.log.Warn("unknown event type in check_usage", "event_type", eventType)
		return CheckResult{Allowed: true}
	}

	plan := m.getCachedPlan(ctx, orgID)

	if hardCapPlans[plan] {
		allowance, hasAllowance := freeTierAllowances[dimension]
		if hasAllowance && allowance > 0 {
			period := time.Now().UTC().Format("2006-01")
			usageKey := fmt.Sprintf("usage:%s:%s:%s", orgID, dimension, period)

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

	// Check budget pause flag. No key (redis.Nil) means not paused; any other
	// error leaves the flag unknown, so the action is refused.
	pauseKey := fmt.Sprintf("pause:%s:%s", orgID, dimension)
	pauseCtx, cancel := context.WithTimeout(ctx, redisRequestTimeout)
	paused, err := m.rdb.Get(pauseCtx, pauseKey).Result()
	cancel()
	if err != nil && !errors.Is(err, redis.Nil) {
		m.log.Warn("budget pause check failed, refusing", "err", err, "org", orgID)
		return quotaUnavailable(dimension)
	}
	if err == nil && paused != "" {
		return CheckResult{
			Allowed:   false,
			ErrorCode: "BUDGET_PAUSED",
			Reason:    fmt.Sprintf("Usage paused — budget limit set for %s", dimension),
			Dimension: dimension,
		}
	}

	return CheckResult{Allowed: true, Dimension: dimension}
}

// getCachedPlan returns the org's billing plan from Redis cache, falling back to PG.
func (m *Metering) getCachedPlan(ctx context.Context, orgID string) string {
	cacheKey := fmt.Sprintf("plan:%s", orgID)

	getCtx, cancel := context.WithTimeout(ctx, redisRequestTimeout)
	cached, err := m.rdb.Get(getCtx, cacheKey).Result()
	cancel()
	if err == nil && cached != "" {
		return cached
	}

	if m.pg == nil {
		return "free"
	}

	const q = `SELECT plan FROM usage_organizationsubscription
		WHERE organization_id = $1 AND deleted = false LIMIT 1`

	var plan string
	pgCtx, pgCancel := context.WithTimeout(ctx, planLookupTimeout)
	err = m.pg.QueryRow(pgCtx, q, orgID).Scan(&plan)
	pgCancel()
	if err != nil {
		if !errors.Is(err, pgx.ErrNoRows) {
			m.log.Warn("plan lookup failed", "err", err, "org", orgID)
			// Apply the fallback to this check, but retry the lookup next time.
			return "free"
		}
		plan = "free"
	}

	setCtx, setCancel := context.WithTimeout(ctx, redisRequestTimeout)
	_ = m.rdb.SetEx(setCtx, cacheKey, plan, 5*time.Minute).Err()
	setCancel()

	return plan
}
