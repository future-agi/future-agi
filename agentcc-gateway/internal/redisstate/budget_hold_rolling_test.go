package redisstate

import (
	"context"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// The budget scripts before a hold could be admitted alone, copied verbatim as
// an "old replica" still running during a rolling upgrade. Do not edit them to
// match the current scripts: they pin the hold format that old and new
// replicas share.
const oldBudgetHoldSweepLua = `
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

var oldRecordSpend = redis.NewScript(`
local key = KEYS[1]
local model_field = ARGV[2]
local ttl = tonumber(ARGV[3])
local receipt_ttl = tonumber(ARGV[4] or '0')
if receipt_ttl > 0 and redis.call('HEXISTS', KEYS[2], key) == 1 then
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
if receipt_ttl > 0 then
    redis.call('HSET', KEYS[2], key, ARGV[1])
    if redis.call('TTL', KEYS[2]) < receipt_ttl then
        redis.call('EXPIRE', KEYS[2], receipt_ttl)
    end
end
-- The stored integer as a string: a Lua number above 2^53 is not exact.
return redis.call('HGET', key, 'total')
`)

var oldReserveHold = redis.NewScript(`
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
if not amount or amount <= 0 then
    return -1
end
` + oldBudgetHoldSweepLua + `
local spent = tonumber(redis.call('HGET', key, 'total') or '0')
local held_total = tonumber(redis.call('HGET', held_key, 'total') or '0')
if limit > 0 and (spent + held_total + amount) > limit then
    return -1
end
if model_field ~= '' and model_limit > 0 then
    local model_spent = tonumber(redis.call('HGET', key, model_field) or '0')
    local model_held = tonumber(redis.call('HGET', held_key, model_field) or '0')
    if (model_spent + model_held + amount) > model_limit then
        return -2
    end
end
redis.call('HSET', holds_key, hold_id, tostring(amount) .. '|' .. model_field)
redis.call('ZADD', holdexp_key, expire_ms, hold_id)
redis.call('HINCRBY', held_key, 'total', amount)
if model_field ~= '' then
    redis.call('HINCRBY', held_key, model_field, amount)
end
if meta_ttl > 0 then
    redis.call('EXPIRE', holds_key, meta_ttl)
    redis.call('EXPIRE', holdexp_key, meta_ttl)
    redis.call('EXPIRE', held_key, meta_ttl)
end
return spent + held_total + amount
`)

var oldReleaseHold = redis.NewScript(`
local holds_key = KEYS[1]
local holdexp_key = KEYS[2]
local held_key = KEYS[3]
local hold_id = ARGV[1]
local now_ms = tonumber(ARGV[2])
` + oldBudgetHoldSweepLua + `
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

type rollingBudget struct {
	t     *testing.T
	store *BudgetStore
	rdb   redis.UniversalClient
}

func newRollingBudget(t *testing.T) *rollingBudget {
	s, rdb, prefix := agentBudgetTestStore(t)
	return &rollingBudget{t: t, store: NewBudgetStore(s.client, prefix), rdb: rdb}
}

func (r *rollingBudget) keys() []string {
	base, holds, exp, held := r.store.holdKeys("org", "key", "k", "daily")
	return []string{base, holds, exp, held}
}

func (r *rollingBudget) run(s *redis.Script, keys []string, args ...any) int64 {
	r.t.Helper()
	n, err := s.Run(context.Background(), r.rdb, keys, args...).Int64()
	if err != nil {
		r.t.Fatal(err)
	}
	return n
}

// oldReserve and newReserve hold usd for model "m" under a $1 limit, which is
// also the model's.
func (r *rollingBudget) oldReserve(id string, usd float64, ttl time.Duration) bool {
	r.t.Helper()
	now := time.Now()
	return r.run(oldReserveHold, r.keys(), id, usdToMicros(usd), microUnit, "model:m", microUnit,
		now.Add(ttl).UnixMilli(), now.UnixMilli(), 600) >= 0
}

func (r *rollingBudget) oldRelease(id string) {
	r.t.Helper()
	r.run(oldReleaseHold, r.keys()[1:], id, time.Now().UnixMilli())
}

func (r *rollingBudget) newReserve(id string, usd float64, ttl time.Duration, admitLone bool) bool {
	r.t.Helper()
	_, allowed, ok := r.store.ReserveHold("org", "key", "k", "daily", "m", id, usd, 1, 1, ttl, admitLone)
	if !ok {
		r.t.Fatal("the reserve script failed")
	}
	return allowed
}

func (r *rollingBudget) wantHeld(usd float64) {
	r.t.Helper()
	for _, field := range []string{"total", "model:m"} {
		got, err := r.rdb.HGet(context.Background(), r.keys()[3], field).Int64()
		if err != nil && err != redis.Nil {
			r.t.Fatal(err)
		}
		if got != usdToMicros(usd) {
			r.t.Fatalf("held %s = %d micros, want %d", field, got, usdToMicros(usd))
		}
	}
}

func TestBudgetHoldsAcrossOldAndNewReplicas(t *testing.T) {
	t.Run("a new hold counts on an old replica", func(t *testing.T) {
		r := newRollingBudget(t)
		if !r.newReserve("new", 5, time.Minute, true) {
			t.Fatal("a lone call larger than the limit was refused")
		}
		if r.oldReserve("old", 0.1, time.Minute) {
			t.Fatal("an old replica admitted a call next to a hold of the whole limit")
		}
		r.oldRelease("new")
		r.wantHeld(0)
	})
	t.Run("an old hold counts on a new replica", func(t *testing.T) {
		r := newRollingBudget(t)
		if !r.oldReserve("old", 0.6, time.Minute) || r.newReserve("new", 0.6, time.Minute, true) {
			t.Fatal("want the old hold admitted and the new one refused")
		}
		if !r.newReserve("small", 0.4, time.Minute, true) {
			t.Fatal("a call that fits next to the old hold was refused")
		}
		r.store.ReleaseHold("org", "key", "k", "daily", "m", "old")
		r.wantHeld(0.4)
	})
	t.Run("each sweeps the other's expired hold", func(t *testing.T) {
		r := newRollingBudget(t)
		r.newReserve("new", 5, 20*time.Millisecond, true)
		time.Sleep(40 * time.Millisecond)
		if !r.oldReserve("old", 0.6, 20*time.Millisecond) {
			t.Fatal("an old replica did not sweep the expired hold")
		}
		r.wantHeld(0.6)
		time.Sleep(40 * time.Millisecond)
		if !r.newReserve("next", 5, time.Minute, true) {
			t.Fatal("a new replica did not sweep the expired hold")
		}
		r.wantHeld(5)
	})
	t.Run("both record into one total", func(t *testing.T) {
		r := newRollingBudget(t)
		if _, ok := r.store.RecordSpend("org", "key", "k", "daily", "m", 0.2); !ok {
			t.Fatal("record failed")
		}
		r.run(oldRecordSpend, r.keys()[:1], usdToMicros(0.3), "model:m", 60, 0)
		total, perModel, ok := r.store.GetSpend("org", "key", "k", "daily")
		if !ok || total != 0.5 || perModel["m"] != 0.5 || len(perModel) != 1 {
			t.Fatalf("spend %v, per model %v, %v; want 0.5, m:0.5", total, perModel, ok)
		}
	})
}

// Without admitLone a call must fit what is left, alone or not.
func TestReserveHoldStrictRefusesTheLoneCall(t *testing.T) {
	r := newRollingBudget(t)
	if r.newReserve("a", 1.5, time.Minute, false) {
		t.Fatal("strict admitted $1.5 under $1")
	}
	if !r.newReserve("b", 1, time.Minute, false) || r.newReserve("c", 0.1, time.Minute, false) {
		t.Fatal("strict: want $1 admitted and the next call refused")
	}
}

// A spent limit refuses the lone call as well.
func TestReserveHoldLoneCallNeedsAnUnspentLimit(t *testing.T) {
	r := newRollingBudget(t)
	r.store.RecordSpend("org", "key", "k", "daily", "m", 1)
	if r.newReserve("a", 0.1, time.Minute, true) {
		t.Fatal("admitted a call on a spent limit")
	}
}

// A hold whose release never arrived, because its replica stopped, frees the
// budget when its time runs out.
func TestReserveHoldLeftBehindExpires(t *testing.T) {
	r := newRollingBudget(t)
	r.store.at = time.Date(2026, 5, 4, 12, 0, 0, 0, time.UTC)
	if !r.newReserve("left", 1, time.Minute, true) || r.newReserve("next", 0.5, time.Minute, true) {
		t.Fatal("want the whole limit held and the next call refused")
	}
	r.store.at = r.store.at.Add(2 * time.Minute)
	if !r.newReserve("later", 0.5, time.Minute, true) {
		t.Fatal("the hold outlived its time")
	}
}

// The holds of a level share their keys. A short call's hold does not cut the
// life of a longer one's.
func TestAShortHoldLeavesALongOneItsLife(t *testing.T) {
	r := newRollingBudget(t)
	if !r.newReserve("long", 0.4, 30*time.Minute, true) || !r.newReserve("short", 0.4, time.Minute, true) {
		t.Fatal("want both holds admitted")
	}
	for _, key := range r.keys()[1:] {
		if ttl := r.rdb.TTL(context.Background(), key).Val(); ttl <= 30*time.Minute {
			t.Errorf("%s expires in %v, before the 30-minute hold in it", key, ttl)
		}
	}
}
