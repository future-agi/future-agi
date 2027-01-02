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
	// AdmitLimit is the limit of a counter that Allow holds, 0 for one of AllowN's.
	// Once full, it resets when Allow admits the key again, as its refusals say.
	AdmitLimit int64
	// PerReplica marks a count that AddTokens keeps in each replica's own limiter.
	PerReplica bool
}

// CounterWindow is what a counter holds now.
type CounterWindow struct {
	Used int64
	// ResetAt is when the window ends as enforcement tells a refused caller; zero
	// when no window is open.
	ResetAt time.Time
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
	ReadWindows(ctx context.Context, queries []CounterQuery) ([]CounterWindow, error)
	ReadCounters(ctx context.Context, queries []CounterQuery) ([]int64, error)
	ReadLeases(ctx context.Context, keys []string) ([]int64, error)
}

// ReadCounters is ReadWindows without the reset times.
func (r *RateLimiter) ReadCounters(ctx context.Context, queries []CounterQuery) ([]int64, error) {
	windows, err := r.ReadWindows(ctx, queries)
	if err != nil || windows == nil {
		return nil, err
	}
	out := make([]int64, len(windows))
	for i, w := range windows {
		out[i] = w.Used
	}
	return out, nil
}

// ReadWindows reads each query's count and window from where enforcement keeps it: the
// local limiter for a PerReplica count, else Redis. Allow's counters carry no cluster
// hash tag, so they are read apart from AllowN's, in a round trip of their own.
func (r *RateLimiter) ReadWindows(ctx context.Context, queries []CounterQuery) ([]CounterWindow, error) {
	if len(queries) == 0 {
		return nil, nil
	}
	if r.client == nil || !r.client.Available() {
		return r.localReadWindows(ctx, queries)
	}
	out := make([]CounterWindow, len(queries))
	for _, group := range []struct {
		holds func(CounterQuery) bool
		read  func(context.Context, []CounterQuery) ([]CounterWindow, error)
	}{
		{func(q CounterQuery) bool { return q.PerReplica }, r.localReadWindows},
		{func(q CounterQuery) bool { return !q.PerReplica && q.AdmitLimit > 0 }, r.sharedReadWindows},
		{func(q CounterQuery) bool { return !q.PerReplica && q.AdmitLimit <= 0 }, r.sharedReadWindows},
	} {
		var part []CounterQuery
		var at []int
		for i, q := range queries {
			if group.holds(q) {
				part, at = append(part, q), append(at, i)
			}
		}
		if len(part) == 0 {
			continue
		}
		windows, err := group.read(ctx, part)
		if err != nil {
			return nil, err
		}
		for i, w := range windows {
			out[at[i]] = w
		}
	}
	return out, nil
}

// sharedReadWindows reads the queries in one Redis MGET round trip, falling back to
// the local limiter when Redis fails.
func (r *RateLimiter) sharedReadWindows(ctx context.Context, queries []CounterQuery) ([]CounterWindow, error) {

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
		return r.localReadWindows(ctx, queries)
	}

	out := make([]CounterWindow, len(queries))
	for i, q := range queries {
		if 2*i+1 >= len(raw) {
			break
		}
		out[i] = q.window(parseRedisInt64(raw[2*i+1]), parseRedisInt64(raw[2*i]), nowMs)
	}
	return out, nil
}

// window is the state of q's counter at nowMs from the counts of its previous and
// current windows, by the arithmetic of the script that enforces it.
func (q CounterQuery) window(prev, curr, nowMs int64) CounterWindow {
	seconds := q.effectiveWindowSeconds()
	if now := nowMs / 1000; q.AdmitLimit > 0 && seconds == windowSeconds {
		if used := slidingTotal(prev, curr, now%windowSeconds); used >= q.AdmitLimit {
			wait := secondsUntilAdmitted(prev, curr, int(q.AdmitLimit), now)
			return CounterWindow{Used: used, ResetAt: time.Unix(now+int64(wait), 0)}
		}
	}
	wMs := seconds * 1000
	left := wMs - nowMs%wMs
	used := int64(math.Floor(float64(prev)*(float64(left)/float64(wMs)))) + curr
	if used <= 0 {
		return CounterWindow{}
	}
	return CounterWindow{Used: used, ResetAt: time.UnixMilli(nowMs + left)}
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

func (r *RateLimiter) localReadWindows(ctx context.Context, queries []CounterQuery) ([]CounterWindow, error) {
	if reader, ok := r.local.(UsageReader); ok {
		return reader.ReadWindows(ctx, queries)
	}
	return make([]CounterWindow, len(queries)), nil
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
