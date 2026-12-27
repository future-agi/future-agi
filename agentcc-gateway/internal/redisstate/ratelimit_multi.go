package redisstate

import (
	"context"
	"log/slog"
	"strconv"
	"time"

	"github.com/redis/go-redis/v9"
)

const (
	// RPMWindowSeconds is the 60-second sliding window used for RPM and TPM counters.
	RPMWindowSeconds int64 = windowSeconds
	// RPSWindowSeconds is the 1-second sliding window used for RPS counters.
	RPSWindowSeconds int64 = 1
)

// LimitCheck is one counter a request must fit under.
// Key, Limit, Cost and WindowSeconds are inputs; Remaining, Used and
// ResetSeconds are written by AllowN.
type LimitCheck struct {
	// Key names the counter, without the limiter's prefix or window. The
	// per-key RPM counter is the key id, as Allow keys it, so the two paths
	// share one count.
	Key string
	// Limit is the maximum allowed count within the sliding window.
	Limit int64
	// Cost is what an admitted request adds: 1 for a request limit, the
	// request's token estimate for a token limit.
	Cost int64
	// WindowSeconds is the sliding-window size in seconds. Values <= 0 default
	// to RPMWindowSeconds (60); set RPSWindowSeconds (1) for RPS limits.
	WindowSeconds int64
	// Strict enforces total + Cost <= Limit on admission (used for strict TPM
	// once callers bound output token estimates). When false (default), AllowN
	// preserves legacy total >= Limit admission.
	Strict bool

	// Remaining is what is left under Limit once the request is counted (or,
	// for the check that refused, before it), never below 0.
	Remaining int64
	// Used is the count of an admitted request with its Cost, above Limit too.
	Used int64
	// ResetSeconds is when the counter's window rolls, at least 1.
	ResetSeconds int
}

// EffectiveWindowSeconds returns the check's window duration in seconds,
// defaulting to RPMWindowSeconds (60) when unset.
func (c LimitCheck) EffectiveWindowSeconds() int64 {
	if c.WindowSeconds > 0 {
		return c.WindowSeconds
	}
	return RPMWindowSeconds
}

// LimitDecision is what AllowN decided.
type LimitDecision struct {
	// Allowed is true when every check fitted and each Cost was added.
	Allowed bool
	// Refused is the index of the first check that did not fit (-1 when
	// allowed). A refused request adds to no counter.
	Refused int
	// Window identifies the 60-second window where TPM costs were added; Settle
	// adjusts that window.
	Window int64
	// Local is true when the local fallback decided, so Settle goes there.
	Local bool
	// Mirror is what the local fallback decided when it counted the same request
	// for itself, by its own windows; nil when it did not.
	Mirror *LimitDecision
}

// MultiLimiter admits a request only when it fits under every check, and
// counts it against all of them, in one step. Both the in-memory limiter and
// the Redis-backed RateLimiter implement it.
type MultiLimiter interface {
	AllowN(checks []LimitCheck) LimitDecision
	// Settle adds delta (negative to give back) to the counters keys in the
	// window that AllowN decided d in, never taking one below 0. A window that
	// has already expired is left alone.
	Settle(keys []string, d LimitDecision, delta int64)
}

// multiWindowScript evaluates heterogeneous sliding windows (for example 60s
// RPM/TPM and 1s RPS) in one atomic Lua script. A request is admitted only when
// every counter fits under its limit (strict: total + cost <= limit when
// strict == 1; legacy: total < limit when strict == 0); only then is each
// counter incremented.
//
// KEYS[2i-1], KEYS[2i] = counter i's current and previous window keys
// ARGV[1]              = now in unix milliseconds
// ARGV[4i-2], ARGV[4i-1], ARGV[4i], ARGV[4i+1] = counter i's window_ms, limit, cost, strict (0/1)
//
// Returns {0, i, total_i} when counter i refused, else
// {1, 0, total_1 + cost_1, ..., total_n + cost_n}.
var multiWindowScript = redis.NewScript(`
local now_ms = tonumber(ARGV[1])
local n      = #KEYS / 2

local totals = {}
for i = 1, n do
    local w_ms   = tonumber(ARGV[4*i - 2])
    local limit  = tonumber(ARGV[4*i - 1])
    local cost   = tonumber(ARGV[4*i])
    local strict = tonumber(ARGV[4*i + 1])
    local weight = (w_ms - (now_ms % w_ms)) / w_ms
    local curr   = tonumber(redis.call('GET', KEYS[2*i - 1]) or "0")
    local prev   = tonumber(redis.call('GET', KEYS[2*i]) or "0")
    local total  = math.floor(prev * weight) + curr
    if total >= limit or (strict == 1 and cost > 0 and total + cost > limit) then
        return {0, i, total}
    end
    totals[i] = total
end

-- Every counter is created, a cost of 0 included (a token hold with no
-- estimate): the request's settle adds its usage to this key.
local out = {1, 0}
for i = 1, n do
    local w_ms = tonumber(ARGV[4*i - 2])
    local cost = tonumber(ARGV[4*i])
    local key  = KEYS[2*i - 1]
    redis.call('INCRBY', key, cost)
    if redis.call('TTL', key) < 0 then
        local ttl_sec = math.floor((w_ms * 2) / 1000)
        if ttl_sec < 4 then
            ttl_sec = 4
        end
        redis.call('EXPIRE', key, ttl_sec)
    end
    out[#out + 1] = totals[i] + cost
end
return out
`)

// rateSettleScript adds ARGV[1] to each existing key, never below 0, keeping its
// expiry. A key that has expired is not recreated.
var rateSettleScript = redis.NewScript(`
for i = 1, #KEYS do
    if redis.call('EXISTS', KEYS[i]) == 1 then
        local v = redis.call('INCRBY', KEYS[i], ARGV[1])
        if v < 0 then
            redis.call('INCRBY', KEYS[i], -v)
        end
    end
end
return 1
`)

// rateGiveBackScript is rateSettleScript for a negative delta, ARGV[2], and runs once
// for its marker.
var rateGiveBackScript = redis.NewScript(giveBackMarkerLua + `
for i = 2, #KEYS do
    if redis.call('EXISTS', KEYS[i]) == 1 then
        local v = redis.call('INCRBY', KEYS[i], ARGV[2])
        if v < 0 then
            redis.call('INCRBY', KEYS[i], -v)
        end
    end
end
return 1
`)

// counterWindowKey formats a Redis sliding-window counter key. Non-60s windows
// (such as 1s RPS) include ":w<sec>:" so they can never collide with 60s
// RPM/TPM keys at a minute boundary while 60s keys remain compatible with Allow
// and Settle.
func counterWindowKey(prefix, key string, windowSec, windowStart int64) string {
	if windowSec == RPMWindowSeconds {
		return prefix + key + ":" + strconv.FormatInt(windowStart, 10)
	}
	return prefix + key + ":w" + strconv.FormatInt(windowSec, 10) + ":" + strconv.FormatInt(windowStart, 10)
}

func resetSecondsFor(nowMs, windowSec int64) int {
	wMs := windowSec * 1000
	remMs := wMs - (nowMs % wMs)
	reset := int((remMs + 999) / 1000)
	if reset < 1 {
		return 1
	}
	return reset
}

// AllowN checks every counter on Redis in one round trip, or on the local
// limiter when Redis is unavailable or fails.
func (r *RateLimiter) AllowN(checks []LimitCheck) LimitDecision {
	if len(checks) == 0 {
		return LimitDecision{Allowed: true, Refused: -1}
	}
	if r.client == nil || !r.client.Available() {
		return r.localAllowN(checks)
	}

	nowMs := time.Now().UnixMilli()
	nowSec := nowMs / 1000
	minuteWindowStart := nowSec - (nowSec % windowSeconds)

	keys := make([]string, 0, 2*len(checks))
	args := make([]interface{}, 0, 1+4*len(checks))
	args = append(args, nowMs)
	for _, c := range checks {
		w := c.EffectiveWindowSeconds()
		wStart := nowSec - (nowSec % w)
		keys = append(keys,
			counterWindowKey(r.prefix, c.Key, w, wStart),
			counterWindowKey(r.prefix, c.Key, w, wStart-w),
		)
		strictFlag := 0
		if c.Strict {
			strictFlag = 1
		}
		args = append(args, w*1000, c.Limit, c.Cost, strictFlag)
	}

	var result []int64
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	err := r.client.Do(func(rdb redis.UniversalClient) error {
		res, err := multiWindowScript.Run(ctx, rdb, keys, args...).Int64Slice()
		if err != nil {
			return err
		}
		result = res
		return nil
	})
	if err != nil {
		slog.Debug("redis rate limit fallback to local", "checks", len(checks), "error", err)
		return r.localAllowN(checks)
	}

	switch {
	case len(result) == 3 && result[0] == 0 && result[1] >= 1 && int(result[1]) <= len(checks):
		i := int(result[1]) - 1
		checks[i].Remaining = nonNegative(checks[i].Limit - result[2])
		checks[i].ResetSeconds = resetSecondsFor(nowMs, checks[i].EffectiveWindowSeconds())
		return LimitDecision{Refused: i, Window: minuteWindowStart}
	case len(result) == 2+len(checks) && result[0] == 1:
		for i := range checks {
			checks[i].Used = result[2+i]
			checks[i].Remaining = nonNegative(checks[i].Limit - checks[i].Used)
			checks[i].ResetSeconds = resetSecondsFor(nowMs, checks[i].EffectiveWindowSeconds())
		}
		return LimitDecision{Allowed: true, Refused: -1, Window: minuteWindowStart, Mirror: r.mirrorLocal(checks)}
	}
	slog.Debug("redis rate limit: unexpected script reply, fallback to local", "reply", result)
	return r.localAllowN(checks)
}

// Settle adjusts the counters a reservation was added to, on the store that
// took it: Redis for a decision AllowN made there, the local limiter for one
// it made locally. A Redis decision's local mirror is adjusted too, in the
// mirror's own window.
//
// What is given back has a marker (giveBackMarker), so that the client can send it
// again after a fault and it is still taken out once.
func (r *RateLimiter) Settle(keys []string, d LimitDecision, delta int64) {
	if delta == 0 || len(keys) == 0 {
		return
	}
	local, _ := r.local.(MultiLimiter)
	if d.Local {
		if local != nil {
			local.Settle(keys, d, delta)
		}
		return
	}
	// A mirror that refused the request has nothing of it to give back.
	if local != nil && d.Mirror != nil && (d.Mirror.Allowed || delta > 0) {
		local.Settle(keys, *d.Mirror, delta)
	}
	if r.client == nil {
		return
	}
	suffix := ":" + strconv.FormatInt(d.Window, 10)
	full := make([]string, len(keys))
	for i, k := range keys {
		full[i] = r.prefix + k + suffix
	}
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	var err error
	if delta < 0 {
		marked := append([]string{giveBackMarker(full[0])}, full...)
		err = r.client.DoAside(func(rdb redis.UniversalClient) error {
			return rateGiveBackScript.Run(ctx, rdb, marked, giveBackLife, delta).Err()
		})
	} else {
		err = r.client.Do(func(rdb redis.UniversalClient) error {
			return rateSettleScript.Run(ctx, rdb, full, delta).Err()
		})
	}
	if err != nil {
		// The reservation stays counted until its window expires.
		slog.Debug("redis rate limit settle failed", "keys", len(keys), "delta", delta, "error", err)
	}
}

// mirrorLocal adds a request Redis admitted to the local fallback's counters
// too, so the fallback is warm when Redis stops taking writes (OME-1159: a
// noeviction Redis at its memory cap refuses the counter INCR while reads
// still answer) and admits only what is left of the minute, not a fresh
// limit's burst. The local answer is only kept for Settle: Redis decided.
func (r *RateLimiter) mirrorLocal(checks []LimitCheck) *LimitDecision {
	m, ok := r.local.(MultiLimiter)
	if !ok {
		return nil
	}
	d := m.AllowN(append([]LimitCheck(nil), checks...))
	d.Local = true
	return &d
}

// localAllowN is AllowN on the local fallback. A local limiter that cannot
// check several counters at once is asked one counter at a time.
func (r *RateLimiter) localAllowN(checks []LimitCheck) LimitDecision {
	if m, ok := r.local.(MultiLimiter); ok {
		d := m.AllowN(checks)
		d.Local = true
		return d
	}
	for i := range checks {
		allowed, remaining, reset := r.local.Allow(checks[i].Key, int(checks[i].Limit))
		checks[i].Used, checks[i].Remaining, checks[i].ResetSeconds = checks[i].Limit-int64(remaining), int64(remaining), reset
		if !allowed {
			return LimitDecision{Refused: i, Local: true}
		}
	}
	return LimitDecision{Allowed: true, Refused: -1, Local: true}
}

func nonNegative(n int64) int64 {
	if n < 0 {
		return 0
	}
	return n
}
