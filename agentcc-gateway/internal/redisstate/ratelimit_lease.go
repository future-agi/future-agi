package redisstate

import (
	"context"
	"log/slog"
	"time"

	"github.com/redis/go-redis/v9"
)

// ConcurrencyLimiter bounds how many requests hold a lease on a key at once
// (the org's per_key_max_parallel). Both the in-memory limiter and the
// Redis-backed RateLimiter implement it.
type ConcurrencyLimiter interface {
	// Acquire takes a lease named id on key when fewer than limit are held.
	// A lease nobody releases ends after ttl, so a dead pod frees its slot.
	// local is true when the in-memory limiter decided, so Release goes there.
	Acquire(key, id string, limit int64, ttl time.Duration) (ok bool, local bool)
	// Release gives the lease back; releasing one that has ended is a no-op.
	Release(key, id string, local bool)
}

// leaseAcquireScript keeps a key's leases in a ZSET of id -> expiry (unix ms).
//
// KEYS[1] = the lease set
// ARGV[1] = now (unix ms), ARGV[2] = limit, ARGV[3] = lease id, ARGV[4] = ttl (ms)
//
// Returns 1 when the lease was taken, 0 when the key holds limit leases.
var leaseAcquireScript = redis.NewScript(`
local now = tonumber(ARGV[1])
local ttl = tonumber(ARGV[4])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then
    return 0
end
redis.call('ZADD', KEYS[1], now + ttl, ARGV[3])
local cur_pttl = redis.call('PTTL', KEYS[1])
if cur_pttl < ttl then
    redis.call('PEXPIRE', KEYS[1], ttl)
end
return 1
`)

// Acquire takes a lease on Redis, or on the local limiter when Redis is
// unavailable or fails.
func (r *RateLimiter) Acquire(key, id string, limit int64, ttl time.Duration) (bool, bool) {
	if r.client == nil || !r.client.Available() {
		return r.localAcquire(key, id, limit, ttl)
	}
	var granted int64
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	err := r.client.Do(func(rdb redis.UniversalClient) error {
		n, err := leaseAcquireScript.Run(ctx, rdb, []string{r.prefix + key},
			time.Now().UnixMilli(), limit, id, ttl.Milliseconds()).Int64()
		granted = n
		return err
	})
	if err != nil {
		slog.Debug("redis lease fallback to local", "key", key, "error", err)
		return r.localAcquire(key, id, limit, ttl)
	}
	return granted == 1, false
}

// Release gives a lease back on the store that granted it.
func (r *RateLimiter) Release(key, id string, local bool) {
	if local {
		if c, ok := r.local.(ConcurrencyLimiter); ok {
			c.Release(key, id, true)
		}
		return
	}
	if r.client == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	err := r.client.Do(func(rdb redis.UniversalClient) error {
		return rdb.ZRem(ctx, r.prefix+key, id).Err()
	})
	if err != nil {
		// The lease ends with its TTL.
		slog.Debug("redis lease release failed", "key", key, "error", err)
	}
}

// localAcquire leases on the local fallback. A local limiter that cannot
// lease admits the request: the limit is then not enforced, as a token limit
// is not on a limiter with no token budget.
func (r *RateLimiter) localAcquire(key, id string, limit int64, ttl time.Duration) (bool, bool) {
	if c, ok := r.local.(ConcurrencyLimiter); ok {
		ok, _ := c.Acquire(key, id, limit, ttl)
		return ok, true
	}
	return true, true
}
