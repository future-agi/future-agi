package redisstate

import (
	"context"
	"crypto/rand"
	"fmt"
	"log/slog"
	"math"
	"strconv"
	"strings"
	"sync"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/redis/go-redis/v9"
)

type reserveHoldWarnKey struct {
	org   string
	level string
}

const (
	reserveHoldWarnInterval   = 30 * time.Second
	maxReserveHoldWarnEntries = 1024
)

type reserveHoldWarnLimiter struct {
	mu     sync.Mutex
	lastAt map[reserveHoldWarnKey]time.Time
}

func (l *reserveHoldWarnLimiter) allow(org, level string, now time.Time) bool {
	if l == nil {
		return true
	}
	key := reserveHoldWarnKey{org: org, level: level}
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.lastAt == nil {
		l.lastAt = make(map[reserveHoldWarnKey]time.Time)
	}
	if last, ok := l.lastAt[key]; ok && now.Sub(last) < reserveHoldWarnInterval {
		return false
	}
	if len(l.lastAt) >= maxReserveHoldWarnEntries {
		for k, ts := range l.lastAt {
			if now.Sub(ts) >= reserveHoldWarnInterval {
				delete(l.lastAt, k)
			}
		}
		if len(l.lastAt) >= maxReserveHoldWarnEntries {
			clear(l.lastAt)
		}
	}
	l.lastAt[key] = now
	return true
}

// BudgetStore provides Redis-backed budget counter operations.
// All monetary values are stored as integer microdollars (1 USD = 1,000,000)
// to avoid floating-point drift from HINCRBYFLOAT.
type BudgetStore struct {
	client               *Client
	prefix               string
	operation            string
	at                   time.Time
	guardKey, guardToken string
	receiptTTL           time.Duration
	reserveHoldWarn      *reserveHoldWarnLimiter
}

func (s *BudgetStore) shouldWarnReserveHold(org, level string, now time.Time) bool {
	return s.reserveHoldWarn.allow(org, level, now)
}

const microUnit = 1_000_000 // 1 USD = 1,000,000 microdollars

// DefaultReceiptTTL is the least lifetime of an operation receipt when the
// store is not configured: the default 720h video job retention plus the 24h
// window in which a terminal job may still settle.
const DefaultReceiptTTL = 744 * time.Hour

// NewBudgetStore creates a Redis-backed budget store.
func NewBudgetStore(client *Client, prefix string) *BudgetStore {
	if prefix == "" {
		prefix = "agentcc:budget:"
	}
	return &BudgetStore{client: client, prefix: prefix, reserveHoldWarn: &reserveHoldWarnLimiter{}}
}

// budgetKey encodes the period start into the key so period resets happen
// naturally when the date changes. Old keys auto-expire via TTL.
//
// Monthly and total keys end in the bare start date: once the name is
// canonical, only monthly starts on an unsuffixed 1st of the month and only
// total starts on 0001-01-01. Daily and weekly keys append the period name, so
// they never share a counter with monthly on the 1st or with each other on a
// Monday.
func (s *BudgetStore) budgetKey(org, level, key, period string) string {
	budgetpkg.NoteUnknownPeriod(period, level)
	period = budgetpkg.CanonicalPeriod(period)
	now := time.Now().UTC()
	if !s.at.IsZero() {
		now = s.at.UTC()
	}
	start := budgetpkg.PeriodStart(period, now)
	startStr := start.Format("2006-01-02")
	var k string
	if key == "" {
		k = fmt.Sprintf("%s%s:%s:%s", s.prefix, org, level, startStr)
	} else {
		k = fmt.Sprintf("%s%s:%s:%s:%s", s.prefix, org, level, key, startStr)
	}
	if period == "daily" || period == "weekly" {
		k += ":" + period
	}
	return k
}

// budgetTTL returns the TTL for a budget key, generously exceeding the period
// so stale keys self-expire without a cron job. "" and unrecognised names get
// the monthly TTL, matching the monthly key they are stored under.
func budgetTTL(period string) time.Duration {
	switch budgetpkg.CanonicalPeriod(period) {
	case "daily":
		return 48 * time.Hour
	case "weekly":
		return 8 * 24 * time.Hour
	case "monthly":
		return 35 * 24 * time.Hour
	case "total":
		return 0 // no expiry
	default:
		return 35 * 24 * time.Hour
	}
}

func usdToMicros(usd float64) int64 {
	return int64(math.Round(usd * microUnit))
}

func microsToUSD(micros int64) float64 {
	return float64(micros) / microUnit
}

// recordSpendScript atomically increments total and per-model spend counters,
// setting TTL on first write. Values are integer microdollars.
//
// KEYS[1] = budget hash key
// KEYS[2] = operation receipt key when ARGV[4] > 0, else the booking's marker, if any
// ARGV[1] = cost in microdollars (int)
// ARGV[2] = model field name ("model:<name>") or "" for no model
// ARGV[3] = TTL in seconds (0 = no expiry)
// ARGV[4] = receipt TTL in seconds (0 = not an operation, no receipt)
// ARGV[5] = the marker's life in seconds
//
// Returns the new total spend in microdollars. A replayed operation or booking
// returns the current total without applying its delta again.
var recordSpendScript = redis.NewScript(`
local key = KEYS[1]
local model_field = ARGV[2]
local ttl = tonumber(ARGV[3])
local receipt_ttl = tonumber(ARGV[4] or '0')
if receipt_ttl > 0 then
    if redis.call('HEXISTS', KEYS[2], key) == 1 then
        return redis.call('HGET', key, 'total') or '0'
    end
elseif KEYS[2] and redis.call('EXISTS', KEYS[2]) == 1 then
    return redis.call('HGET', key, 'total') or '0'
end

-- ARGV[1] is passed as sent: tonumber() makes it a double, and MaxInt64 (a
-- saturated cost) would come back as 2^63, which HINCRBY refuses.
redis.call('HINCRBY', key, 'total', ARGV[1])
if model_field ~= '' then
    redis.call('HINCRBY', key, model_field, ARGV[1])
end
if ttl > 0 then
    local current_ttl = redis.call('TTL', key)
    if current_ttl < 0 then
        redis.call('EXPIRE', key, ttl)
    end
end
if receipt_ttl == 0 then
    if KEYS[2] and ARGV[1] ~= '0' then redis.call('SET', KEYS[2], '1', 'EX', ARGV[5]) end
else
    redis.call('HSET', KEYS[2], key, ARGV[1])
    if redis.call('TTL', KEYS[2]) < receipt_ttl then
        redis.call('EXPIRE', KEYS[2], receipt_ttl)
    end
end
-- The stored integer as a string: a Lua number above 2^53 is not exact.
return redis.call('HGET', key, 'total')
`)

// checkAndRecordScript atomically checks budget limit and records spend.
// Returns -1 if over budget, otherwise the new total in microdollars.
//
// KEYS[1] = budget hash key
// KEYS[2] = operation receipt key (present only when ARGV[6] > 0)
// KEYS[3] = reservation fence (optional; only with a receipt key)
// ARGV[1] = cost in microdollars
// ARGV[2] = limit in microdollars
// ARGV[3] = model field ("model:<name>") or ""
// ARGV[4] = model limit in microdollars (0 = no per-model limit)
// ARGV[5] = TTL in seconds
// ARGV[6] = receipt TTL in seconds (0 = not an operation, no receipt)
// ARGV[7] = reservation fence token
var checkAndRecordScript = redis.NewScript(`
local key = KEYS[1]
local cost = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local model_field = ARGV[3]
local model_limit = tonumber(ARGV[4])
local ttl = tonumber(ARGV[5])
local receipt_ttl = tonumber(ARGV[6] or '0')
if #KEYS > 2 and redis.call('GET', KEYS[3]) ~= ARGV[7] then
    return redis.error_reply('reservation fence lost')
end
if receipt_ttl > 0 and redis.call('HEXISTS', KEYS[2], key) == 1 then
    return redis.call('HGET', key, 'total') or '0'
end

local spent = tonumber(redis.call('HGET', key, 'total') or "0")
if limit > 0 and spent + cost > limit then
    return -1
end

if model_field ~= '' and model_limit > 0 then
    local model_spent = tonumber(redis.call('HGET', key, model_field) or "0")
    if model_spent + cost > model_limit then
        return -2
    end
end

-- ARGV[1] is passed as sent: tonumber() makes it a double, and MaxInt64 (a
-- saturated cost) would come back as 2^63, which HINCRBY refuses.
redis.call('HINCRBY', key, 'total', ARGV[1])
if model_field ~= '' then
    redis.call('HINCRBY', key, model_field, ARGV[1])
end
if ttl > 0 then
    local current_ttl = redis.call('TTL', key)
    if current_ttl < 0 then
        redis.call('EXPIRE', key, ttl)
    end
end
if receipt_ttl > 0 then
    redis.call('HSET', KEYS[2], key, ARGV[1])
    if redis.call('TTL', KEYS[2]) < receipt_ttl then
        redis.call('EXPIRE', KEYS[2], receipt_ttl)
    end
end
-- The stored integer as a string: a Lua number above 2^53 is not exact.
return redis.call('HGET', key, 'total')
`)

// RecordSpend records cost to a budget counter in Redis.
// Returns the new total spend in USD, or (-1, false) if unavailable.
func (s *BudgetStore) RecordSpend(org, level, key, period, model string, cost float64) (float64, bool) {
	return s.RecordSpendOnce(rand.Text(), org, level, key, period, model, cost)
}

// RecordSpendOnce is RecordSpend for a caller that sends a cost again when it had no
// answer: the same id counts once while its marker stays (bookingLife).
func (s *BudgetStore) RecordSpendOnce(id, org, level, key, period, model string, cost float64) (float64, bool) {
	return s.recordSpend(id, false, org, level, key, period, model, cost)
}

// RecordLateSpend is RecordSpend for the call id, which waited for its cost: it counts
// once, whichever gateways book it and however often.
func (s *BudgetStore) RecordLateSpend(id, org, level, key, period, model string, cost float64) bool {
	_, ok := s.recordSpend(id, true, org, level, key, period, model, cost)
	return ok
}

func (s *BudgetStore) recordSpend(id string, late bool, org, level, key, period, model string, cost float64) (float64, bool) {
	if s.client == nil || !s.client.Available() {
		return -1, false
	}

	redisKey := s.budgetKey(org, level, key, period)
	costMicros := models.SpendMicros(cost)
	modelField := ""
	if model != "" {
		modelField = "model:" + model
	}
	ttl := budgetTTL(period)
	ttlSec := int64(ttl.Seconds())
	keys, receiptSec := s.receiptKeys(redisKey, period)
	// In braces: a Redis in cluster mode runs a script only on keys of one slot. For a
	// name with a brace of its own there is no such marker, but for a late call: that needs
	// the credits, which have keys of more than one slot anyway.
	if receiptSec == 0 && (late || !strings.Contains(redisKey[len(s.prefix):], "}")) {
		keys = append(keys, s.prefix+"sent:{"+redisKey+"}:"+id)
	}

	var newTotal int64
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()

	err := s.client.Do(func(rdb redis.UniversalClient) error {
		res, err := recordSpendScript.Run(ctx, rdb,
			keys,
			costMicros, modelField, ttlSec, receiptSec, s.client.markerLife(late),
		).Int64()
		if err != nil {
			return err
		}
		newTotal = res
		return nil
	})

	if err != nil {
		slog.Debug("redis budget record failed", "org", org, "level", level, "error", err)
		return -1, false
	}

	return microsToUSD(newTotal), true
}

// GetSpend retrieves the current spend from Redis.
// Returns (totalSpend, perModelSpend, ok).
func (s *BudgetStore) GetSpend(org, level, key, period string) (float64, map[string]float64, bool) {
	if s.client == nil || !s.client.Available() {
		return 0, nil, false
	}

	redisKey := s.budgetKey(org, level, key, period)

	var fields map[string]string
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()

	err := s.client.Do(func(rdb redis.UniversalClient) error {
		var err error
		fields, err = rdb.HGetAll(ctx, redisKey).Result()
		return err
	})

	if err != nil {
		return 0, nil, false
	}
	total, perModel := parseSpend(fields)
	return total, perModel, true
}

// GetSpends is GetSpend for several levels of org, in one round trip. The
// readings are in the order of levels.
func (s *BudgetStore) GetSpends(org string, levels []budgetpkg.SpendLevel) []budgetpkg.SpendReading {
	readings := make([]budgetpkg.SpendReading, len(levels))
	if len(levels) == 0 || !s.Available() {
		return readings
	}
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()

	cmds := make([]*redis.MapStringStringCmd, len(levels))
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		_, err := rdb.Pipelined(ctx, func(pipe redis.Pipeliner) error {
			for i, l := range levels {
				cmds[i] = pipe.HGetAll(ctx, s.budgetKey(org, l.Level, l.Key, l.Period))
			}
			return nil
		})
		return err
	})
	if err != nil {
		slog.Debug("redis budget batch read failed", "org", org, "error", err)
	}
	for i, cmd := range cmds {
		if cmd == nil {
			continue // the breaker opened: nothing was asked
		}
		if fields, err := cmd.Result(); err == nil {
			readings[i].Total, readings[i].PerModel = parseSpend(fields)
			readings[i].OK = true
		}
	}
	return readings
}

// parseSpend reads a counter hash. One that does not exist yet has no fields
// and no spend.
func parseSpend(fields map[string]string) (total float64, perModel map[string]float64) {
	if len(fields) == 0 {
		return 0, nil
	}
	perModel = make(map[string]float64)
	for field, value := range fields {
		micros, _ := strconv.ParseInt(value, 10, 64)
		if field == "total" {
			total = microsToUSD(micros)
		} else if strings.HasPrefix(field, "model:") {
			perModel[field[6:]] = microsToUSD(micros)
		}
	}
	return total, perModel
}

// SeedSpendAt pins the Redis key to the window checked by the caller, even
// if the clock rolls over between snapshot validation and the Redis write.
func (s *BudgetStore) SeedSpendAt(org, level, key, period string, at time.Time, totalSpend float64, modelSpend map[string]float64) bool {
	pinned := *s
	pinned.at = at
	return pinned.SeedSpend(org, level, key, period, totalSpend, modelSpend)
}

// SeedSpend sets initial spend values. Used at startup to seed from PostgreSQL.
// Skips seeding if the key already exists (another replica may have seeded and
// real traffic may have incremented the counters since then).
func (s *BudgetStore) SeedSpend(org, level, key, period string, totalSpend float64, modelSpend map[string]float64) bool {
	if s.client == nil || !s.client.Available() {
		return false
	}

	redisKey := s.budgetKey(org, level, key, period)
	ttl := budgetTTL(period)

	ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancel()

	err := s.client.Do(func(rdb redis.UniversalClient) error {
		// Check if key already exists — don't overwrite counters that may
		// have been incremented by real traffic since another replica seeded.
		exists, err := rdb.Exists(ctx, redisKey).Result()
		if err != nil {
			return err
		}
		if exists > 0 {
			return nil // already seeded
		}

		pipe := rdb.Pipeline()
		pipe.HSet(ctx, redisKey, "total", usdToMicros(totalSpend))
		for model, spend := range modelSpend {
			pipe.HSet(ctx, redisKey, "model:"+model, usdToMicros(spend))
		}
		if ttl > 0 {
			pipe.Expire(ctx, redisKey, ttl)
		}
		_, err = pipe.Exec(ctx)
		return err
	})

	if err != nil {
		slog.Warn("redis budget seed failed", "org", org, "level", level, "error", err)
		return false
	}
	return true
}

// Available returns true if Redis is reachable.
func (s *BudgetStore) Available() bool {
	return s.client != nil && s.client.Available()
}

// CheckAndRecordSpend reserves spend atomically with the existing limit-checking
// script. allowed=false, ok=true means a budget rejection; ok=false means Redis
// could not confirm the operation. Callers must fail closed on the latter.
func (s *BudgetStore) CheckAndRecordSpend(org, level, key, period, model string, cost, limit, modelLimit float64) (total float64, allowed, ok bool) {
	if s.client == nil || !s.client.Available() || cost < 0 || limit < 0 || modelLimit < 0 || math.IsNaN(cost) || math.IsNaN(limit) || math.IsNaN(modelLimit) || math.IsInf(cost, 0) || math.IsInf(limit, 0) || math.IsInf(modelLimit, 0) || cost >= float64(math.MaxInt64)/microUnit || limit >= float64(math.MaxInt64)/microUnit || modelLimit >= float64(math.MaxInt64)/microUnit {
		return -1, false, false
	}
	modelField := ""
	if model != "" {
		modelField = "model:" + model
	}
	// A reservation fence is only meaningful with the receipt that dedups it.
	if s.guardKey != "" && s.operation == "" {
		return -1, false, false
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	var result int64
	keys, receiptSec := s.receiptKeys(s.budgetKey(org, level, key, period), period)
	if s.guardKey != "" {
		keys = append(keys, s.guardKey)
	}
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		var err error
		result, err = checkAndRecordScript.Run(ctx, rdb, keys, models.SpendMicros(cost), usdToMicros(limit), modelField, usdToMicros(modelLimit), int64(budgetTTL(period).Seconds()), receiptSec, s.guardToken).Int64()
		return err
	})
	if err != nil {
		return -1, false, false
	}
	if result < 0 {
		return -1, false, true
	}
	return microsToUSD(result), true, true
}

// WithOperation pins a signed RecordSpend delta to its reservation period and
// atomically deduplicates it with a receipt kept outside the counter hash.
// Copies are immutable and safe across concurrent jobs; the ordinary plugin
// path is unchanged.
func (s *BudgetStore) WithOperation(id string, at time.Time) *BudgetStore {
	copy := *s
	copy.operation = id
	copy.at = at
	return &copy
}

// WithReceiptTTL sets the least lifetime of operation receipts written by the
// returned copy. A receipt never expires before the counter hash it protects.
func (s *BudgetStore) WithReceiptTTL(ttl time.Duration) *BudgetStore {
	copy := *s
	copy.receiptTTL = ttl
	return &copy
}

// receiptKey holds one operation's receipts, one field per counter hash it
// changed. Receipts stay out of the counter hashes so ordinary budget reads
// (HGETALL on every chat request) do not grow with video volume, and the
// counters keep their period TTL.
func (s *BudgetStore) receiptKey() string { return s.prefix + "receipt:" + s.operation }

// receiptKeys returns the script keys for a counter hash and the receipt TTL
// in seconds, which is zero for ordinary (non-operation) spend.
func (s *BudgetStore) receiptKeys(counter, period string) ([]string, int64) {
	if s.operation == "" {
		return []string{counter}, 0
	}
	ttl := s.receiptTTL
	if ttl <= 0 {
		ttl = DefaultReceiptTTL
	}
	ttl = max(ttl, budgetTTL(period))
	return []string{counter, s.receiptKey()}, max(int64(ttl/time.Second), 1)
}

// WithReservation fences acceptance against orphan recovery. The existing
// CheckAndRecordSpend script checks this guard atomically with the budget debit.
func (s *BudgetStore) WithReservation(id string, at time.Time, guardKey, token string) *BudgetStore {
	copy := s.WithOperation(id, at)
	copy.guardKey, copy.guardToken = guardKey, token
	return copy
}

// OperationApplied distinguishes a lost reservation reply from an uncharged
// scope. The receipt is written atomically with the counter change.
func (s *BudgetStore) OperationApplied(ctx context.Context, org, level, key, period string) (bool, error) {
	if s.operation == "" {
		return false, fmt.Errorf("budget operation id required")
	}
	var applied bool
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		var err error
		applied, err = rdb.HExists(ctx, s.receiptKey(), s.budgetKey(org, level, key, period)).Result()
		return err
	})
	return applied, err
}

const budgetHoldSweepLua = `
local expired = redis.call('ZRANGEBYSCORE', holdexp_key, '-inf', now_ms, 'LIMIT', 0, 64)
for i = 1, #expired do
    local hid = expired[i]
    local raw = redis.call('HGET', holds_key, hid)
    if raw then
        local sep = string.find(raw, '|', 1, true)
        local amt = tonumber(sep and string.sub(raw, 1, sep - 1) or raw) or 0
        local mf = sep and string.sub(raw, sep + 1) or ''
        if amt > 0 then
            local cur_t = tonumber(redis.call('HGET', held_key, 'total') or '0')
            local next_t = cur_t - amt
            if next_t < 0 then next_t = 0 end
            redis.call('HSET', held_key, 'total', next_t)
            if mf ~= '' then
                local cur_m = tonumber(redis.call('HGET', held_key, mf) or '0')
                local next_m = cur_m - amt
                if next_m < 0 then next_m = 0 end
                redis.call('HSET', held_key, mf, next_m)
            end
        end
    end
    redis.call('HDEL', holds_key, hid)
    redis.call('ZREM', holdexp_key, hid)
end
`

var reserveBudgetHoldScript = redis.NewScript(`
local key = KEYS[1]
local holds_key = KEYS[2]
local holdexp_key = KEYS[3]
local held_key = KEYS[4]
local hold_id = ARGV[1]
local amount = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local model_field = ARGV[4]
local model_limit = tonumber(ARGV[5])
local expire_ms = tonumber(ARGV[6])
local now_ms = tonumber(ARGV[7])
local meta_ttl = tonumber(ARGV[8])
local admit_lone = ARGV[9] == '1'
if not amount or amount <= 0 then
    return -1
end
` + budgetHoldSweepLua + `
local spent = tonumber(redis.call('HGET', key, 'total') or '0')
local held_total = tonumber(redis.call('HGET', held_key, 'total') or '0')
-- What the id holds already is replaced: it does not count against its own
-- request, and it stays as it is when the new amount is refused.
local own = redis.call('HGET', holds_key, hold_id)
local own_amt, own_field = 0, ''
if own then
    local sep = string.find(own, '|', 1, true)
    own_amt = tonumber(sep and string.sub(own, 1, sep - 1) or own) or 0
    own_field = sep and string.sub(own, sep + 1) or ''
end
held_total = math.max(held_total - own_amt, 0)
-- admit_lone: with nothing else held, a call passes while the limit is not
-- spent, even when its amount is more than what is left.
local function refused(cap, used, held)
    if admit_lone then
        return used >= cap or (held > 0 and used + held + amount > cap)
    end
    return used + held + amount > cap
end
if limit > 0 and refused(limit, spent, held_total) then
    return -1
end
if model_field ~= '' and model_limit > 0 then
    local model_spent = tonumber(redis.call('HGET', key, model_field) or '0')
    local model_held = tonumber(redis.call('HGET', held_key, model_field) or '0')
    if own_field == model_field then
        model_held = math.max(model_held - own_amt, 0)
    end
    for i = 10, #ARGV do
        local alias = ARGV[i]
        if alias ~= '' and alias ~= model_field then
            model_spent = model_spent + tonumber(redis.call('HGET', key, alias) or '0')
            local alias_held = tonumber(redis.call('HGET', held_key, alias) or '0')
            if own_field == alias then
                alias_held = math.max(alias_held - own_amt, 0)
            end
            model_held = model_held + alias_held
        end
    end
    if refused(model_limit, model_spent, model_held) then
        return -2
    end
end
if own_amt > 0 then
    redis.call('HSET', held_key, 'total', held_total)
    if own_field ~= '' then
        local own_held = tonumber(redis.call('HGET', held_key, own_field) or '0')
        redis.call('HSET', held_key, own_field, math.max(own_held - own_amt, 0))
    end
end
redis.call('HSET', holds_key, hold_id, tostring(amount) .. '|' .. model_field)
redis.call('ZADD', holdexp_key, expire_ms, hold_id)
redis.call('HINCRBY', held_key, 'total', amount)
if model_field ~= '' then
    redis.call('HINCRBY', held_key, model_field, amount)
end
-- Only ever made longer: a longer call's hold is in the same keys.
for _, k in ipairs({holds_key, holdexp_key, held_key}) do
    if redis.call('TTL', k) < meta_ttl then
        redis.call('EXPIRE', k, meta_ttl)
    end
end
return spent + held_total + amount
`)

var releaseBudgetHoldScript = redis.NewScript(`
local holds_key = KEYS[1]
local holdexp_key = KEYS[2]
local held_key = KEYS[3]
local hold_id = ARGV[1]
local now_ms = tonumber(ARGV[2])
` + budgetHoldSweepLua + `
local raw = redis.call('HGET', holds_key, hold_id)
if not raw then
    return 1
end
local sep = string.find(raw, '|', 1, true)
local amt = tonumber(sep and string.sub(raw, 1, sep - 1) or raw) or 0
local mf = sep and string.sub(raw, sep + 1) or ''
redis.call('HDEL', holds_key, hold_id)
redis.call('ZREM', holdexp_key, hold_id)
if amt > 0 then
    local cur_t = tonumber(redis.call('HGET', held_key, 'total') or '0')
    local next_t = cur_t - amt
    if next_t < 0 then next_t = 0 end
    redis.call('HSET', held_key, 'total', next_t)
    if mf ~= '' then
        local cur_m = tonumber(redis.call('HGET', held_key, mf) or '0')
        local next_m = cur_m - amt
        if next_m < 0 then next_m = 0 end
        redis.call('HSET', held_key, mf, next_m)
    end
end
return 1
`)

func (s *BudgetStore) holdKeys(org, level, key, period string) (budgetKey, holdsKey, holdExpKey, heldKey string) {
	base := s.budgetKey(org, level, key, period)
	return base, base + ":holds", base + ":holdexp", base + ":held"
}

// ReserveHold atomically checks recorded spend + active cross-replica holds +
// amount against limit and modelLimit, and records a bounded-TTL hold in Redis.
// admitLone lets a call through while nothing else is held and the limit is
// not spent, though amount is more than what is left. A hold already placed
// under holdID is replaced, and kept when the new one is refused. Optional
// modelAliases name legacy model keys (without the "model:" prefix) whose
// recorded spend and active holds are summed atomically alongside model.
func (s *BudgetStore) ReserveHold(org, level, key, period, model, holdID string, amount, limit, modelLimit float64, ttl time.Duration, admitLone bool, modelAliases ...string) (float64, bool, bool) {
	if s.client == nil || holdID == "" || amount <= 0 || math.IsNaN(amount) || math.IsInf(amount, 0) || limit < 0 || modelLimit < 0 || math.IsNaN(limit) || math.IsNaN(modelLimit) {
		return -1, false, false
	}
	if !s.client.Available() {
		now := time.Now().UTC()
		if !s.at.IsZero() {
			now = s.at.UTC()
		}
		if s.shouldWarnReserveHold(org, level, now) {
			slog.Warn("redis budget reserve-hold unavailable", "org", org, "level", level)
		}
		return -1, false, false
	}
	if ttl <= 0 {
		ttl = 5 * time.Minute
	}
	now := time.Now().UTC()
	if !s.at.IsZero() {
		now = s.at.UTC()
	}
	modelField := ""
	if model != "" {
		modelField = "model:" + model
	}
	metaTTL := max(int64((ttl*2)/time.Second), 600)
	bKey, holdsKey, holdExpKey, heldKey := s.holdKeys(org, level, key, period)

	args := make([]any, 0, 9+len(modelAliases))
	args = append(args,
		holdID, models.SpendMicros(amount), usdToMicros(limit), modelField, usdToMicros(modelLimit),
		now.Add(ttl).UnixMilli(), now.UnixMilli(), metaTTL, admitLone,
	)
	if modelField != "" && modelLimit > 0 && len(modelAliases) > 0 {
		var seen map[string]struct{}
		if len(modelAliases) > 1 {
			seen = make(map[string]struct{}, len(modelAliases))
		}
		for _, alias := range modelAliases {
			if alias == "" || alias == model {
				continue
			}
			if seen != nil {
				if _, dup := seen[alias]; dup {
					continue
				}
				seen[alias] = struct{}{}
			}
			args = append(args, "model:"+alias)
		}
	}

	var result int64
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		var err error
		result, err = reserveBudgetHoldScript.Run(ctx, rdb,
			[]string{bKey, holdsKey, holdExpKey, heldKey},
			args...,
		).Int64()
		return err
	})
	if err != nil {
		if s.shouldWarnReserveHold(org, level, now) {
			slog.Warn("redis budget reserve-hold failed", "org", org, "level", level, "error", err)
		} else {
			slog.Debug("redis budget reserve-hold failed", "org", org, "level", level, "error", err)
		}
		return -1, false, false
	}
	if result < 0 {
		return -1, false, true
	}
	return microsToUSD(result), true, true
}

// extendBudgetHoldScript lets the hold ARGV[1] live until ARGV[2] (ms), and its keys
// for ARGV[3] seconds more. Nothing gets shorter. It returns 0 without such a hold.
var extendBudgetHoldScript = redis.NewScript(`
local holds_key, holdexp_key, held_key = KEYS[1], KEYS[2], KEYS[3]
if redis.call('HEXISTS', holds_key, ARGV[1]) == 0 then return 0 end
if tonumber(redis.call('ZSCORE', holdexp_key, ARGV[1]) or '0') < tonumber(ARGV[2]) then
    redis.call('ZADD', holdexp_key, ARGV[2], ARGV[1])
end
for _, k in ipairs({holds_key, holdexp_key, held_key}) do
    if redis.call('TTL', k) < tonumber(ARGV[3]) then redis.call('EXPIRE', k, ARGV[3]) end
end
return 1
`)

// ExtendHold lets a hold live for ttl from now, when that is longer than it would. It
// checks no limit and adds nothing. held is false when holdID holds nothing any more.
func (s *BudgetStore) ExtendHold(org, level, key, period, holdID string, ttl time.Duration) (held, ok bool) {
	if s.client == nil || !s.client.Available() || holdID == "" || ttl <= 0 {
		return false, false
	}
	now := time.Now().UTC()
	if !s.at.IsZero() {
		now = s.at.UTC()
	}
	_, holdsKey, holdExpKey, heldKey := s.holdKeys(org, level, key, period)
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		var err error
		held, err = extendBudgetHoldScript.Run(ctx, rdb, []string{holdsKey, holdExpKey, heldKey},
			holdID, now.Add(ttl).UnixMilli(), max(int64((ttl*2)/time.Second), 600)).Bool()
		return err
	})
	if err != nil {
		slog.Warn("redis budget extend-hold failed; the hold may end before its call is booked", "org", org, "level", level, "error", err)
		return false, false
	}
	return held, true
}

// ReleaseHold idempotently releases a cross-replica budget hold.
func (s *BudgetStore) ReleaseHold(org, level, key, period, model, holdID string) bool {
	if s.client == nil || !s.client.Available() || holdID == "" {
		return false
	}
	now := time.Now().UTC()
	if !s.at.IsZero() {
		now = s.at.UTC()
	}
	_, holdsKey, holdExpKey, heldKey := s.holdKeys(org, level, key, period)
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		return releaseBudgetHoldScript.Run(ctx, rdb,
			[]string{holdsKey, holdExpKey, heldKey},
			holdID, now.UnixMilli(),
		).Err()
	})
	if err != nil {
		slog.Warn("redis budget release-hold failed; the hold counts until it expires", "org", org, "level", level, "error", err)
		return false
	}
	return true
}
