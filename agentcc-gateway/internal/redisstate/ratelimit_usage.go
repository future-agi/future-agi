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

// ReadCounters reads the current sliding-window value for each query in one
// Redis MGET round trip, falling back to the local limiter when Redis is
// unavailable.
func (r *RateLimiter) ReadCounters(ctx context.Context, queries []CounterQuery) ([]int64, error) {
	if len(queries) == 0 {
		return nil, nil
	}
	if r.client == nil || !r.client.Available() {
		return r.localReadCounters(ctx, queries)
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
		return r.localReadCounters(ctx, queries)
	}

	out := make([]int64, len(queries))
	for i, q := range queries {
		if 2*i+1 >= len(raw) {
			break
		}
		wMs := q.effectiveWindowSeconds() * 1000
		weight := float64(wMs-(nowMs%wMs)) / float64(wMs)
		curr := parseRedisInt64(raw[2*i])
		prev := parseRedisInt64(raw[2*i+1])
		out[i] = int64(math.Floor(float64(prev)*weight)) + curr
	}
	return out, nil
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

func (r *RateLimiter) localReadCounters(ctx context.Context, queries []CounterQuery) ([]int64, error) {
	if reader, ok := r.local.(UsageReader); ok {
		return reader.ReadCounters(ctx, queries)
	}
	return make([]int64, len(queries)), nil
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
