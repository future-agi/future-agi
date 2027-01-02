package ratelimit

import (
	"context"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// Acquire takes a lease named id on key when fewer than limit are held
// (redisstate.ConcurrencyLimiter). A lease that nobody released ends after
// ttl.
func (r *RateLimiter) Acquire(key, id string, limit int64, ttl time.Duration) (bool, bool) {
	now := time.Now()

	r.mu.Lock()
	defer r.mu.Unlock()

	held := r.leases[key]
	for lease, expires := range held {
		if !expires.After(now) {
			delete(held, lease)
		}
	}
	if int64(len(held)) >= limit {
		return false, true
	}
	if r.leases == nil {
		r.leases = make(map[string]map[string]time.Time)
	}
	if held == nil {
		held = make(map[string]time.Time)
		r.leases[key] = held
	}
	held[id] = now.Add(ttl)
	return true, true
}

// AcquireN atomically acquires a lease across every scope in checks only when
// all scopes have room (redisstate.MultiConcurrencyLimiter).
func (r *RateLimiter) AcquireN(checks []redisstate.LeaseCheck, id string, ttl time.Duration) redisstate.LeaseDecision {
	if len(checks) == 0 {
		return redisstate.LeaseDecision{Allowed: true, Refused: -1, Local: true}
	}
	if ttl <= 0 {
		ttl = redisstate.DefaultLeaseTTL
	}
	now := time.Now()

	r.mu.Lock()
	defer r.mu.Unlock()

	for i := range checks {
		held := r.leases[checks[i].Key]
		for lease, expires := range held {
			if !expires.After(now) {
				delete(held, lease)
			}
		}
		active := int64(len(held))
		if active >= checks[i].Limit {
			checks[i].Active = active
			checks[i].Remaining = 0
			return redisstate.LeaseDecision{Refused: i, Local: true}
		}
	}

	if r.leases == nil {
		r.leases = make(map[string]map[string]time.Time)
	}
	expiry := now.Add(ttl)
	for i := range checks {
		held := r.leases[checks[i].Key]
		if held == nil {
			held = make(map[string]time.Time)
			r.leases[checks[i].Key] = held
		}
		held[id] = expiry
		active := int64(len(held))
		checks[i].Active = active
		rem := checks[i].Limit - active
		if rem < 0 {
			rem = 0
		}
		checks[i].Remaining = rem
	}
	return redisstate.LeaseDecision{Allowed: true, Refused: -1, Local: true}
}

// RenewN extends an active in-memory lease without resurrecting a released or
// expired lease (redisstate.MultiConcurrencyLimiter).
func (r *RateLimiter) RenewN(keys []string, id string, ttl time.Duration, _ bool) {
	if len(keys) == 0 || id == "" {
		return
	}
	if ttl <= 0 {
		ttl = redisstate.DefaultLeaseTTL
	}
	now := time.Now()
	expiry := now.Add(ttl)

	r.mu.Lock()
	defer r.mu.Unlock()

	for _, key := range keys {
		held := r.leases[key]
		if expires, ok := held[id]; ok && expires.After(now) {
			held[id] = expiry
		}
	}
}

// Release gives a lease back.
func (r *RateLimiter) Release(key, id string, _ bool) {
	r.mu.Lock()
	defer r.mu.Unlock()

	held := r.leases[key]
	delete(held, id)
	if len(held) == 0 {
		delete(r.leases, key)
	}
}

// ReleaseN releases a lease across every key in keys (redisstate.MultiConcurrencyLimiter).
func (r *RateLimiter) ReleaseN(keys []string, id string, _ bool) {
	if len(keys) == 0 || id == "" {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()

	for _, key := range keys {
		held := r.leases[key]
		delete(held, id)
		if len(held) == 0 {
			delete(r.leases, key)
		}
	}
}

// ReadLeases counts active (non-expired) leases for each key without mutating
// state (redisstate.UsageReader).
func (r *RateLimiter) ReadLeases(_ context.Context, keys []string) ([]int64, error) {
	if len(keys) == 0 {
		return nil, nil
	}
	now := time.Now()
	out := make([]int64, len(keys))

	r.mu.Lock()
	defer r.mu.Unlock()

	for i, key := range keys {
		var count int64
		for _, expires := range r.leases[key] {
			if expires.After(now) {
				count++
			}
		}
		out[i] = count
	}
	return out, nil
}
