package redisstate

import (
	"context"
	"errors"
	"log/slog"
	"sync"
	"time"

	"github.com/redis/go-redis/v9"
)

const (
	// DefaultLeaseTTL bounds how long an unreleased concurrency lease remains
	// occupied if a gateway pod crashes mid-request.
	DefaultLeaseTTL = 30 * time.Second
	// DefaultLeaseRenewInterval is how often an active request refreshes its
	// concurrency lease while in flight.
	DefaultLeaseRenewInterval = 10 * time.Second
	minLeaseRenewInterval     = 10 * time.Millisecond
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

// LeaseCheck is one concurrency scope a request must fit under.
// Key and Limit are inputs; Active and Remaining are written by AcquireN.
type LeaseCheck struct {
	Key       string
	Limit     int64
	Active    int64
	Remaining int64
}

// LeaseDecision is what AcquireN decided.
type LeaseDecision struct {
	Allowed bool
	Refused int  // index of first full scope, -1 when allowed
	Local   bool // true when the local fallback decided
}

// MultiConcurrencyLimiter extends ConcurrencyLimiter with atomic multi-scope
// acquire, renewal (for lease keepalive), and batched release.
type MultiConcurrencyLimiter interface {
	ConcurrencyLimiter
	AcquireN(checks []LeaseCheck, id string, ttl time.Duration) LeaseDecision
	RenewN(keys []string, id string, ttl time.Duration, local bool)
	ReleaseN(keys []string, id string, local bool)
}

// leaseAcquireScript keeps a key's leases in a ZSET of id -> expiry (unix ms)
// using Redis's own TIME clock so pod wall-clock skew cannot prematurely expire
// or retain leases across replicas.
//
// KEYS[1] = the lease set
// ARGV[1] = limit, ARGV[2] = lease id, ARGV[3] = ttl (ms)
//
// Returns 1 when the lease was taken, 0 when the key holds limit leases.
var leaseAcquireScript = redis.NewScript(`
local t   = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local ttl = tonumber(ARGV[3])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then
    return 0
end
redis.call('ZADD', KEYS[1], now + ttl, ARGV[2])
local cur_pttl = redis.call('PTTL', KEYS[1])
if cur_pttl < ttl then
    redis.call('PEXPIRE', KEYS[1], ttl)
end
return 1
`)

// leaseAcquireMultiScript atomically acquires a lease across every ZSET key in
// KEYS only when all keys are under their respective limits, using Redis TIME.
//
// KEYS[1..n] = lease ZSET keys
// ARGV[1] = lease id, ARGV[2] = ttl (ms)
// ARGV[2+i] = limit for KEYS[i]
//
// Returns {0, i, active_i} on refusal, else {1, 0, active_1, ..., active_n}.
var leaseAcquireMultiScript = redis.NewScript(`
local t   = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local id  = ARGV[1]
local ttl = tonumber(ARGV[2])
local n   = #KEYS

local counts = {}
for i = 1, n do
    redis.call('ZREMRANGEBYSCORE', KEYS[i], '-inf', now)
    local active = redis.call('ZCARD', KEYS[i])
    local limit  = tonumber(ARGV[2 + i])
    if active >= limit then
        return {0, i, active}
    end
    counts[i] = active
end

local out = {1, 0}
for i = 1, n do
    redis.call('ZADD', KEYS[i], now + ttl, id)
    local cur_pttl = redis.call('PTTL', KEYS[i])
    if cur_pttl < ttl then
        redis.call('PEXPIRE', KEYS[i], ttl)
    end
    out[#out + 1] = counts[i] + 1
end
return out
`)

// leaseRenewMultiScript extends an existing lease's expiry using Redis TIME
// without resurrecting a lease that has already been released or expired.
//
// KEYS[1..n] = lease ZSET keys
// ARGV[1] = lease id, ARGV[2] = ttl (ms)
var leaseRenewMultiScript = redis.NewScript(`
local t   = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local id  = ARGV[1]
local ttl = tonumber(ARGV[2])
for i = 1, #KEYS do
    local score = tonumber(redis.call('ZSCORE', KEYS[i], id))
    if score ~= nil and score > now then
        redis.call('ZADD', KEYS[i], 'XX', now + ttl, id)
        local cur_pttl = redis.call('PTTL', KEYS[i])
        if cur_pttl >= 0 and cur_pttl < ttl then
            redis.call('PEXPIRE', KEYS[i], ttl)
        end
    end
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
			limit, id, ttl.Milliseconds()).Int64()
		granted = n
		return err
	})
	if err != nil {
		slog.Debug("redis lease fallback to local", "key", key, "error", err)
		if errors.Is(err, context.DeadlineExceeded) {
			r.Release(key, id, false)
		}
		return r.localAcquire(key, id, limit, ttl)
	}
	return granted == 1, false
}

// AcquireN atomically acquires a lease across every scope in checks on Redis,
// or falls back to the local limiter when Redis is unavailable or fails.
func (r *RateLimiter) AcquireN(checks []LeaseCheck, id string, ttl time.Duration) LeaseDecision {
	if len(checks) == 0 {
		return LeaseDecision{Allowed: true, Refused: -1}
	}
	if ttl <= 0 {
		ttl = DefaultLeaseTTL
	}
	if r.client == nil || !r.client.Available() {
		return r.localAcquireN(checks, id, ttl)
	}

	rawKeys := make([]string, len(checks))
	keys := make([]string, len(checks))
	args := make([]interface{}, 0, 2+len(checks))
	args = append(args, id, ttl.Milliseconds())
	for i, c := range checks {
		rawKeys[i] = c.Key
		keys[i] = r.prefix + c.Key
		args = append(args, c.Limit)
	}

	var result []int64
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	err := r.client.Do(func(rdb redis.UniversalClient) error {
		res, err := leaseAcquireMultiScript.Run(ctx, rdb, keys, args...).Int64Slice()
		if err != nil {
			return err
		}
		result = res
		return nil
	})
	if err != nil {
		slog.Debug("redis multi-lease fallback to local", "checks", len(checks), "error", err)
		// Best-effort cleanup so a timed-out AcquireN that committed on Redis
		// does not hold leases for the full TTL before local fallback runs.
		if errors.Is(err, context.DeadlineExceeded) {
			r.ReleaseN(rawKeys, id, false)
		}
		return r.localAcquireN(checks, id, ttl)
	}

	switch {
	case len(result) == 3 && result[0] == 0 && result[1] >= 1 && int(result[1]) <= len(checks):
		i := int(result[1]) - 1
		checks[i].Active = result[2]
		checks[i].Remaining = nonNegative(checks[i].Limit - result[2])
		return LeaseDecision{Refused: i}
	case len(result) == 2+len(checks) && result[0] == 1:
		for i := range checks {
			checks[i].Active = result[2+i]
			checks[i].Remaining = nonNegative(checks[i].Limit - result[2+i])
		}
		return LeaseDecision{Allowed: true, Refused: -1}
	}
	slog.Debug("redis multi-lease: unexpected script reply, fallback to local", "reply", result)
	return r.localAcquireN(checks, id, ttl)
}

// RenewN extends an active multi-scope lease on the store that granted it.
func (r *RateLimiter) RenewN(keys []string, id string, ttl time.Duration, local bool) {
	if len(keys) == 0 || id == "" {
		return
	}
	if ttl <= 0 {
		ttl = DefaultLeaseTTL
	}
	if local {
		if m, ok := r.local.(MultiConcurrencyLimiter); ok {
			m.RenewN(keys, id, ttl, true)
		}
		return
	}
	if r.client == nil || !r.client.Available() {
		return
	}
	full := make([]string, len(keys))
	for i, k := range keys {
		full[i] = r.prefix + k
	}
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	err := r.client.Do(func(rdb redis.UniversalClient) error {
		return leaseRenewMultiScript.Run(ctx, rdb, full, id, ttl.Milliseconds()).Err()
	})
	if err != nil {
		slog.Debug("redis lease renew failed", "keys", len(keys), "error", err)
	}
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

// ReleaseN releases a lease across all keys on the store that granted it.
func (r *RateLimiter) ReleaseN(keys []string, id string, local bool) {
	if len(keys) == 0 || id == "" {
		return
	}
	if local {
		if m, ok := r.local.(MultiConcurrencyLimiter); ok {
			m.ReleaseN(keys, id, true)
			return
		}
		if c, ok := r.local.(ConcurrencyLimiter); ok {
			for _, k := range keys {
				c.Release(k, id, true)
			}
		}
		return
	}
	if r.client == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	err := r.client.Do(func(rdb redis.UniversalClient) error {
		pipe := rdb.Pipeline()
		for _, k := range keys {
			pipe.ZRem(ctx, r.prefix+k, id)
		}
		_, err := pipe.Exec(ctx)
		return err
	})
	if err != nil {
		slog.Debug("redis multi-lease release failed", "keys", len(keys), "error", err)
	}
}

// StartLeaseKeepalive renews an acquired multi-scope lease until stop is called
// or ctx is canceled. Calling stop is idempotent and waits for the keepalive
// goroutine to exit before returning, so a subsequent ReleaseN cannot race an
// in-flight renewal.
func StartLeaseKeepalive(
	ctx context.Context,
	limiter MultiConcurrencyLimiter,
	keys []string,
	id string,
	local bool,
	ttl, interval time.Duration,
) (stop func()) {
	if limiter == nil || len(keys) == 0 || id == "" {
		return func() {}
	}
	if ttl <= 0 {
		ttl = DefaultLeaseTTL
	}
	if interval <= 0 {
		interval = DefaultLeaseRenewInterval
	}
	if interval >= ttl {
		interval = ttl / 3
		if interval < minLeaseRenewInterval {
			interval = minLeaseRenewInterval
		}
	}

	keyCopy := append([]string(nil), keys...)
	stopCh := make(chan struct{})
	done := make(chan struct{})
	go func() {
		defer close(done)
		ticker := time.NewTicker(interval)
		defer ticker.Stop()
		for {
			select {
			case <-ticker.C:
				limiter.RenewN(keyCopy, id, ttl, local)
			case <-stopCh:
				return
			case <-ctx.Done():
				return
			}
		}
	}()

	var once sync.Once
	return func() {
		once.Do(func() {
			close(stopCh)
		})
		<-done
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

func (r *RateLimiter) localAcquireN(checks []LeaseCheck, id string, ttl time.Duration) LeaseDecision {
	if m, ok := r.local.(MultiConcurrencyLimiter); ok {
		d := m.AcquireN(checks, id, ttl)
		d.Local = true
		return d
	}
	if c, ok := r.local.(ConcurrencyLimiter); ok {
		acquired := make([]string, 0, len(checks))
		for i := range checks {
			ok, _ := c.Acquire(checks[i].Key, id, checks[i].Limit, ttl)
			if !ok {
				for _, k := range acquired {
					c.Release(k, id, true)
				}
				checks[i].Active = checks[i].Limit
				checks[i].Remaining = 0
				return LeaseDecision{Refused: i, Local: true}
			}
			acquired = append(acquired, checks[i].Key)
		}
	}
	return LeaseDecision{Allowed: true, Refused: -1, Local: true}
}
