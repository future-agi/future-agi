package redisstate

import (
	"context"
	"log/slog"
	"math"
	"strconv"
	"time"

	"github.com/redis/go-redis/v9"
)

// CounterQuery names one sliding-window rate-limit counter to inspect.
type CounterQuery struct {
	Key           string
	WindowSeconds int64 // <= 0 defaults to RPMWindowSeconds (60)
}

func (q CounterQuery) effectiveWindowSeconds() int64 {
	if q.WindowSeconds > 0 {
		return q.WindowSeconds
	}
	return RPMWindowSeconds
}

// UsageReader provides bounded, point-in-time reads of configured rate-limit
// counters and active concurrency leases (never KEYS or SCAN).
type UsageReader interface {
	ReadCounters(ctx context.Context, queries []CounterQuery) ([]int64, error)
	ReadLeases(ctx context.Context, keys []string) ([]int64, error)
}

// CounterResetReader is an optional extension to UsageReader that also returns
// the exact Retry-After seconds until each at-limit counter drops below its limit.
type CounterResetReader interface {
	ReadCountersWithReset(ctx context.Context, queries []CounterQuery, limits []int64) ([]int64, []int, error)
}

// ReadCounters reads the current sliding-window value for each query in one
// Redis MGET round trip, falling back to the local limiter when Redis is
// unavailable.
func (r *RateLimiter) ReadCounters(ctx context.Context, queries []CounterQuery) ([]int64, error) {
	if len(queries) == 0 {
		return nil, nil
	}
	if r.client == nil || !r.client.Available() {
		counts, _, err := r.localReadCountersWithReset(ctx, queries, nil)
		return counts, err
	}

	nowMs := time.Now().UnixMilli()
	nowSec := nowMs / 1000
	redisKeys := make([]string, 0, 2*len(queries))
	for _, q := range queries {
		w := q.effectiveWindowSeconds()
		wStart := nowSec - (nowSec % w)
		redisKeys = append(redisKeys,
			counterWindowKey(r.prefix, q.Key, w, wStart),
			counterWindowKey(r.prefix, q.Key, w, wStart-w),
		)
	}

	var raw []interface{}
	// A caller's ended deadline is not a Redis failure: see MCPSessionStore.do.
	readCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 500*time.Millisecond)
	defer cancel()
	err := r.client.Do(func(rdb redis.UniversalClient) error {
		vals, err := rdb.MGet(readCtx, redisKeys...).Result()
		if err != nil {
			return err
		}
		raw = vals
		return nil
	})
	if err != nil {
		slog.Debug("redis rate limit counter read fallback to local", "queries", len(queries), "error", err)
		var limits []int64
		if lims := sinkLimitsFromCtx(ctx); lims != nil {
			limits = *lims
		}
		counts, resets, localErr := r.localReadCountersWithReset(ctx, queries, limits)
		if sink, ok := ctx.Value(counterResetSinkKey{}).(*[]int); ok && sink != nil {
			*sink = resets
		}
		return counts, localErr
	}

	var limits []int64
	if lims := sinkLimitsFromCtx(ctx); lims != nil {
		limits = *lims
	}
	out, resets := computeCounterResults(queries, limits, raw, nowMs, nowSec)
	if sink, ok := ctx.Value(counterResetSinkKey{}).(*[]int); ok && sink != nil {
		*sink = resets
	}
	return out, nil
}

type counterResetSinkKey struct{}
type counterResetLimitsKey struct{}

func sinkLimitsFromCtx(ctx context.Context) *[]int64 {
	if lims, ok := ctx.Value(counterResetLimitsKey{}).(*[]int64); ok && lims != nil {
		return lims
	}
	return nil
}

// ReadCountersWithReset reads the current sliding-window value and exact
// Retry-After seconds for each query in one Redis MGET round trip, falling back
// to the local limiter when Redis is unavailable.
func (r *RateLimiter) ReadCountersWithReset(ctx context.Context, queries []CounterQuery, limits []int64) ([]int64, []int, error) {
	if len(queries) == 0 {
		return nil, nil, nil
	}
	if r.client == nil || !r.client.Available() {
		return r.localReadCountersWithReset(ctx, queries, limits)
	}
	var resets []int
	readCtx := context.WithValue(ctx, counterResetSinkKey{}, &resets)
	readCtx = context.WithValue(readCtx, counterResetLimitsKey{}, &limits)
	counts, err := r.ReadCounters(readCtx, queries)
	if err != nil {
		return nil, nil, err
	}
	if resets == nil {
		resets = make([]int, len(queries))
	}
	return counts, resets, nil
}

func computeCounterResults(queries []CounterQuery, limits []int64, raw []interface{}, nowMs, nowSec int64) ([]int64, []int) {
	out := make([]int64, len(queries))
	resets := make([]int, len(queries))
	for i, q := range queries {
		if 2*i+1 >= len(raw) {
			break
		}
		w := q.effectiveWindowSeconds()
		wMs := w * 1000
		weight := float64(wMs-(nowMs%wMs)) / float64(wMs)
		curr := parseRedisInt64(raw[2*i])
		prev := parseRedisInt64(raw[2*i+1])
		out[i] = int64(math.Floor(float64(prev)*weight)) + curr
		if i < len(limits) && limits[i] > 0 && out[i] >= limits[i] {
			resets[i] = secondsUntilAdmittedForWindow(prev, curr, limits[i], nowSec, w)
		}
	}
	return out, resets
}

func secondsUntilAdmittedForWindow(prev, curr, limit, now, w int64) int {
	if w <= 0 {
		w = windowSeconds
	}
	window := now / w
	for wait := int64(1); wait < 3*w; wait++ {
		at := now + wait
		elapsed := at % w
		var total int64
		switch at / w {
		case window:
			weight := float64(w-elapsed) / float64(w)
			total = int64(math.Floor(float64(prev)*weight)) + curr
		case window + 1:
			weight := float64(w-elapsed) / float64(w)
			total = int64(math.Floor(float64(curr) * weight))
		}
		if total < limit {
			return int(wait)
		}
	}
	return int(2 * w)
}

var leaseCountMultiScript = redis.NewScript(`
local t   = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local out = {}
for i = 1, #KEYS do
    out[i] = redis.call('ZCOUNT', KEYS[i], '(' .. now, '+inf')
end
return out
`)

// ReadLeases returns the number of active (non-expired) leases for each key in
// one Redis round trip using Redis TIME, falling back to the local limiter
// when Redis is unavailable.
func (r *RateLimiter) ReadLeases(ctx context.Context, keys []string) ([]int64, error) {
	if len(keys) == 0 {
		return nil, nil
	}
	if r.client == nil || !r.client.Available() {
		return r.localReadLeases(ctx, keys)
	}

	full := make([]string, len(keys))
	for i, k := range keys {
		full[i] = r.prefix + k
	}
	var counts []int64
	// A caller's ended deadline is not a Redis failure: see MCPSessionStore.do.
	readCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 500*time.Millisecond)
	defer cancel()
	err := r.client.Do(func(rdb redis.UniversalClient) error {
		res, err := leaseCountMultiScript.Run(readCtx, rdb, full).Int64Slice()
		if err != nil {
			return err
		}
		counts = res
		return nil
	})
	if err != nil {
		slog.Debug("redis rate limit lease read fallback to local", "keys", len(keys), "error", err)
		return r.localReadLeases(ctx, keys)
	}
	return counts, nil
}

func (r *RateLimiter) localReadCountersWithReset(ctx context.Context, queries []CounterQuery, limits []int64) ([]int64, []int, error) {
	if reader, ok := r.local.(CounterResetReader); ok {
		return reader.ReadCountersWithReset(ctx, queries, limits)
	}
	if reader, ok := r.local.(UsageReader); ok {
		counts, err := reader.ReadCounters(ctx, queries)
		return counts, nil, err
	}
	return make([]int64, len(queries)), nil, nil
}

func (r *RateLimiter) localReadLeases(ctx context.Context, keys []string) ([]int64, error) {
	if reader, ok := r.local.(UsageReader); ok {
		return reader.ReadLeases(ctx, keys)
	}
	return make([]int64, len(keys)), nil
}

func parseRedisInt64(v interface{}) int64 {
	switch val := v.(type) {
	case string:
		n, _ := strconv.ParseInt(val, 10, 64)
		return n
	case []byte:
		n, _ := strconv.ParseInt(string(val), 10, 64)
		return n
	case int64:
		return val
	default:
		return 0
	}
}
