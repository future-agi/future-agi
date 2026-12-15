package auth

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"strconv"
	"strings"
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

// checkObserveIngestPoolLua evaluates the shared 1 GB/month free allowance across
// Observe ingest (taking the max of collector bytes and consumer GB) plus Gateway
// logs GB. Returns {effective_bytes, any_key_present} or {-1, any_key_present}
// when effective_bytes + amount exceeds limit.
var checkObserveIngestPoolLua = `
local obs_raw = redis.call('GET', KEYS[1])
local cons_raw = redis.call('GET', KEYS[2])
local gw_raw = redis.call('GET', KEYS[3])
local limit = tonumber(ARGV[1])
local amount = tonumber(ARGV[2]) or 0
local had_any = (obs_raw or cons_raw or gw_raw) and 1 or 0
local obs_bytes = tonumber(obs_raw) or 0
local cons_gb = tonumber(cons_raw) or 0
local cons_bytes = math.floor(cons_gb * 1000000000 + 0.5)
local gw_gb = tonumber(gw_raw) or 0
local gw_bytes = math.floor(gw_gb * 1000000000 + 0.5)
local effective = math.max(obs_bytes, cons_bytes) + gw_bytes
if limit < 0 then return {effective, had_any} end
if (effective + amount) > limit then return {-1, had_any} end
return {effective, had_any}
`

var checkObserveIngestPool = redis.NewScript(checkObserveIngestPoolLua)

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
	if err := checkObserveIngestPool.Load(ctx, rdb).Err(); err != nil {
		log.Warn("observe ingest pool lua script load failed, the first check loads it", "err", err)
	}

	return &Metering{rdb: rdb, pg: pgRead, log: log}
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
		allowance, hasAllowance := freeTierAllowances[dimension]
		if hasAllowance && allowance >= 0 {
			now := time.Now().UTC()
			if dimension == "observe_ingest_gb" {
				if res, handled := m.checkObserveIngestCap(ctx, orgID, now, allowance, amount); handled {
					return res
				}
			} else {
				usageKey := fmt.Sprintf("usage:%s:%s:%s", orgID, dimension, now.Format("2006-01"))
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

// ObserveIngestKey returns the collector-owned monthly Redis byte-counter key
// read by CheckIngestBytes and incremented with INCRBY by UsageEmitter.
// It is intentionally distinct from usage:{org}:observe_ingest_gb:{period},
// which the billing consumer updates in floating-point GB with INCRBYFLOAT.
func ObserveIngestKey(orgID string, at time.Time) string {
	return fmt.Sprintf("obsbytes:%s:%s", orgID, at.UTC().Format("2006-01"))
}

// checkObserveIngestCap enforces the shared 1 GB/month free allowance across
// Observe ingest and Gateway logs for free/developer orgs, backfilling from
// PostgreSQL when Redis counters are absent and admitting funded wallet orgs.
func (m *Metering) checkObserveIngestCap(
	ctx context.Context,
	orgID string,
	now time.Time,
	allowance int64,
	amount int64,
) (CheckResult, bool) {
	period := now.UTC().Format("2006-01")
	obsKey := ObserveIngestKey(orgID, now)
	consObsKey := fmt.Sprintf("usage:%s:observe_ingest_gb:%s", orgID, period)
	gwKey := fmt.Sprintf("usage:%s:gateway_logs_gb:%s", orgID, period)

	quotaCtx, cancel := context.WithTimeout(ctx, redisRequestTimeout)
	vals, err := checkObserveIngestPool.Run(
		quotaCtx,
		m.rdb,
		[]string{obsKey, consObsKey, gwKey},
		fmt.Sprintf("%d", allowance),
		fmt.Sprintf("%d", amount),
	).Int64Slice()
	cancel()
	if err != nil || len(vals) < 2 {
		m.log.Warn("observe ingest quota check lua failed, refusing", "err", err, "org", orgID)
		return quotaUnavailable("observe_ingest_gb"), true
	}

	exceeded := vals[0] == -1
	hadAnyRedisKey := vals[1] == 1

	// When Redis has no counters for the current period (e.g. after a restart),
	// consult Postgres UsageSummary if available so monthly usage is preserved.
	if !exceeded && !hadAnyRedisKey && m.pg != nil {
		pgBytes, pgErr := m.readPeriodSharedIngestBytesPG(ctx, orgID, period)
		if pgErr != nil {
			m.log.Warn("observe ingest postgres backfill failed, refusing", "err", pgErr, "org", orgID)
			return quotaUnavailable("observe_ingest_gb"), true
		}
		if pgBytes+amount > allowance {
			exceeded = true
		}
	}

	if !exceeded {
		return CheckResult{}, false
	}

	// Funded Developer wallets continue ingesting above the 1 GB free pool;
	// check the canonical ledger balance cache before refusing.
	funded, balErr := m.hasPositiveLedgerBalance(ctx, orgID)
	if balErr != nil {
		m.log.Warn("ledger balance check failed, refusing", "err", balErr, "org", orgID)
		return quotaUnavailable("observe_ingest_gb"), true
	}
	if funded {
		return CheckResult{}, false
	}

	return CheckResult{
		Allowed:   false,
		ErrorCode: "FREE_TIER_LIMIT",
		Reason:    "Free tier observe_ingest_gb limit reached",
		Dimension: "observe_ingest_gb",
	}, true
}

func (m *Metering) readPeriodSharedIngestBytesPG(ctx context.Context, orgID, period string) (int64, error) {
	const q = `SELECT COALESCE(SUM(total_usage), 0)::double precision
		FROM usage_usagesummary
		WHERE organization_id = $1 AND period = $2
		  AND dimension IN ('observe_ingest_gb', 'gateway_logs_gb')
		  AND deleted = false`
	pgCtx, cancel := context.WithTimeout(ctx, planLookupTimeout)
	defer cancel()
	var totalGB float64
	if err := m.pg.QueryRow(pgCtx, q, orgID, period).Scan(&totalGB); err != nil {
		return 0, err
	}
	if math.IsNaN(totalGB) || math.IsInf(totalGB, 0) || totalGB <= 0 {
		return 0, nil
	}
	return int64(math.Round(totalGB * 1_000_000_000)), nil
}

func (m *Metering) hasPositiveLedgerBalance(ctx context.Context, orgID string) (bool, error) {
	balCtx, cancel := context.WithTimeout(ctx, redisRequestTimeout)
	raw, err := m.rdb.Get(balCtx, fmt.Sprintf("ledger:balance:%s", orgID)).Result()
	cancel()
	if err != nil {
		if errors.Is(err, redis.Nil) {
			return false, nil
		}
		return false, err
	}
	parts := strings.Split(strings.TrimSpace(raw), ":")
	if len(parts) < 2 {
		return false, nil
	}
	balanceMicros, parseErr := strconv.ParseInt(parts[1], 10, 64)
	if parseErr != nil {
		return false, nil
	}
	return balanceMicros > 0, nil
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
