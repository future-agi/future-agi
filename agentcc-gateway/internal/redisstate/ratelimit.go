package redisstate

import (
	"context"
	"log/slog"
	"math"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/rpm"
	"github.com/redis/go-redis/v9"
)

// slidingWindowScript checks all budgets before incrementing any of them.
// KEYS holds (current, previous) pairs; ARGV holds window, now, then limits.
// Each result tuple is (headroom before admission, prev count, curr count, TTL).
// On rejection the counts, not the counter TTL, determine when to retry.
var slidingWindowScript = redis.NewScript(`
local window = tonumber(ARGV[1])
local weight = (window - tonumber(ARGV[2]) % window) / window
local result = {}
local allowed = true
for i = 1, #KEYS / 2 do
    local curr = tonumber(redis.call('GET', KEYS[2*i-1]) or '0')
    local prev = tonumber(redis.call('GET', KEYS[2*i]) or '0')
    local remaining = tonumber(ARGV[2+i]) - (math.floor(prev * weight) + curr)
    if remaining <= 0 then allowed = false end
    table.insert(result, remaining)
    table.insert(result, prev)
    table.insert(result, curr)
    table.insert(result, 0)
end
if allowed then
    for i = 1, #KEYS / 2 do
        local key = KEYS[2*i-1]
        if redis.call('INCR', key) == 1 then
            redis.call('EXPIRE', key, window * 2)
        end
        result[4*i] = redis.call('TTL', key)
    end
end
return result
`)

const windowSeconds = 60 // 60-second windows for RPM

// RateLimiter implements rate limiting backed by Redis with automatic
// fallback to a local in-memory limiter when Redis is unavailable.
type RateLimiter struct {
	client *Client
	local  LocalLimiter
	prefix string
}

// LocalLimiter is satisfied by the in-memory ratelimit.RateLimiter.
type LocalLimiter interface {
	AllowRequests(budgets ...rpm.Budget) rpm.Decision
	AllowTokens(key string, limit int) (allowed bool, remaining int, resetSeconds int)
	AddTokens(key string, tokens int)
	Stop()
}

// counterKey names a budget's counter. Counters written before key and
// organization budgets had their own namespaces were stored as prefix+rawKeyID,
// so any name that starts with prefix could equal some legacy raw key id. The
// version is therefore folded into the prefix itself: with prefix "a:rl:" new
// counters live under "a:rl2:", which no legacy name (all "a:rl:...") can match.
func counterKey(prefix, budgetKey string) string {
	if strings.HasSuffix(prefix, ":") {
		return strings.TrimSuffix(prefix, ":") + "2:" + budgetKey
	}
	return prefix + "2:" + budgetKey
}

// NewRateLimiter creates a Redis-backed rate limiter.
// If client is nil, all calls go directly to the local fallback.
func NewRateLimiter(client *Client, local LocalLimiter, prefix string) *RateLimiter {
	if prefix == "" {
		prefix = "agentcc:rl:"
	}
	return &RateLimiter{client: client, local: local, prefix: prefix}
}

// Allow checks the rate limit. Returns (allowed, remaining, resetSeconds).
// On Redis failure, falls back to the local limiter.
func (r *RateLimiter) Allow(key string, limit int) (bool, int, int) {
	d := r.AllowRequests(rpm.Budget{Key: key, Limit: limit})
	return d.Allowed, d.Remaining, d.ResetSeconds
}

// AllowRequests makes one atomic decision, including when falling back to local.
func (r *RateLimiter) AllowRequests(budgets ...rpm.Budget) rpm.Decision {
	return r.allowRequestsAt(time.Now().Unix(), budgets...)
}

func (r *RateLimiter) allowRequestsAt(now int64, budgets ...rpm.Budget) rpm.Decision {
	if r.client == nil || !r.client.Available() {
		return r.local.AllowRequests(budgets...)
	}

	windowStart := now - (now % windowSeconds)
	curr := ":" + strconv.FormatInt(windowStart, 10)
	prev := ":" + strconv.FormatInt(windowStart-windowSeconds, 10)
	keys := make([]string, 0, 2*len(budgets))
	args := []any{windowSeconds, now}
	for _, budget := range budgets {
		key := counterKey(r.prefix, budget.Key)
		keys = append(keys, key+curr, key+prev)
		args = append(args, budget.Limit)
	}

	var result []int64
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	err := r.client.Do(func(rdb redis.UniversalClient) error {
		var err error
		result, err = slidingWindowScript.Run(ctx, rdb, keys, args...).Int64Slice()
		return err
	})
	if err != nil || len(result) != 4*len(budgets) {
		slog.Debug("redis rate limit fallback to local", "error", err)
		return r.local.AllowRequests(budgets...)
	}

	decision := rpm.Decision{Allowed: true}
	for i, budget := range budgets {
		row := result[4*i : 4*i+4]
		d := rpm.Decision{Limit: budget.Limit, Allowed: row[0] > 0}
		if d.Allowed {
			d.Remaining = int(row[0] - 1)
			d.ResetSeconds = max(1, int(row[3]))
		} else {
			d.ResetSeconds = secondsUntilAdmitted(row[1], row[2], budget.Limit, now)
		}
		if i == 0 {
			decision = d
		} else {
			decision = decision.Binding(d)
		}
	}
	return decision
}

// slidingTotal is the script's weighted count at a second elapsed into a
// window, computed with the same float arithmetic so the two agree exactly.
func slidingTotal(prev, curr, elapsed int64) int64 {
	weight := float64(windowSeconds-elapsed) / float64(windowSeconds)
	return int64(math.Floor(float64(prev)*weight)) + curr
}

// secondsUntilAdmitted is how long a request refused at unix second now must
// wait, with no other traffic, before the script admits it: later in this
// window as the previous window's weighted share decays, or in the next one,
// where this window's count becomes the previous one. A caller that waits
// exactly this long, as Retry-After tells it to, is admitted; one second less
// is refused.
func secondsUntilAdmitted(prev, curr int64, limit int, now int64) int {
	window := now / windowSeconds
	for wait := int64(1); wait < 3*windowSeconds; wait++ {
		at := now + wait
		elapsed := at % windowSeconds
		var total int64
		switch at / windowSeconds {
		case window:
			total = slidingTotal(prev, curr, elapsed)
		case window + 1:
			total = slidingTotal(curr, 0, elapsed)
		}
		if total < int64(limit) {
			return int(wait)
		}
	}
	return 2 * windowSeconds
}

// AllowTokens and AddTokens hold the token budget in the local limiter, so a
// token limit counts per pod rather than across the cluster. The sliding
// window above is a Lua script this package cannot run in tests without a
// Redis; a second one, counting a number that only the answering pod knows,
// would ship untested. Per-pod matches how providers.max_concurrent already
// behaves: with N replicas the effective limit is N times the configured one,
// which the deployment docs state.
func (r *RateLimiter) AllowTokens(key string, limit int) (bool, int, int) {
	return r.local.AllowTokens(key, limit)
}

func (r *RateLimiter) AddTokens(key string, tokens int) {
	r.local.AddTokens(key, tokens)
}

// Stop stops the local fallback limiter.
func (r *RateLimiter) Stop() {
	r.local.Stop()
}
