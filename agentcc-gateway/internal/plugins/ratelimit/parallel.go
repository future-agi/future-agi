package ratelimit

import (
	"time"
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
