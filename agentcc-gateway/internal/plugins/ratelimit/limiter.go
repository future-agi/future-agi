package ratelimit

import (
	"context"
	"math"
	"strconv"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// Limiter defines the rate limiting interface.
// Both the in-memory RateLimiter and the Redis-backed redisstate.RateLimiter
// satisfy this interface, making the backend pluggable.
type Limiter interface {
	Allow(key string, limit int) (allowed bool, remaining int, resetSeconds int)
	Stop()
}

// TokenLimiter is implemented by a limiter that can also hold a token budget.
//
// Tokens cannot be counted in advance: a request's cost is known only once the
// provider has answered. So the budget is checked before the call and charged
// after it, which lets one request cross the limit before the next is
// refused. A limit meant to bound spend tolerates that; a limit meant to bound
// a single request does not, and is not what this is.
type TokenLimiter interface {
	// AllowTokens reports whether the window still has budget. It charges
	// nothing: AddTokens does that once the cost is known.
	AllowTokens(key string, limit int) (allowed bool, remaining int, resetSeconds int)

	// AddTokens charges tokens against the window.
	AddTokens(key string, tokens int)
}

const (
	windowDuration  = 60 * time.Second
	cleanupInterval = 5 * time.Minute
	staleThreshold  = 2 * windowDuration // evict entries idle for 2 full windows
)

type windowState struct {
	count       int64
	windowStart time.Time
	duration    time.Duration
}

// RateLimiter enforces per-key requests-per-minute limits using fixed windows.
type RateLimiter struct {
	mu      sync.Mutex
	windows map[string]*windowState
	leases  map[string]map[string]time.Time // in-flight leases by key, then id
	stopCh  chan struct{}
}

// NewRateLimiter creates a new in-memory rate limiter with periodic cleanup.
func NewRateLimiter() *RateLimiter {
	rl := &RateLimiter{
		windows: make(map[string]*windowState),
		stopCh:  make(chan struct{}),
	}
	go rl.cleanupLoop()
	return rl
}

// Stop halts the background cleanup goroutine.
func (r *RateLimiter) Stop() {
	close(r.stopCh)
}

func (r *RateLimiter) cleanupLoop() {
	ticker := time.NewTicker(cleanupInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ticker.C:
			r.evictStale()
		case <-r.stopCh:
			return
		}
	}
}

func (r *RateLimiter) evictStale() {
	now := time.Now()
	r.mu.Lock()
	defer r.mu.Unlock()
	for key, w := range r.windows {
		threshold := staleThreshold
		if d := 2 * w.duration; d > threshold {
			threshold = d
		}
		if now.Sub(w.windowStart) > threshold {
			delete(r.windows, key)
		}
	}
	for key, held := range r.leases {
		for lease, expires := range held {
			if !expires.After(now) {
				delete(held, lease)
			}
		}
		if len(held) == 0 {
			delete(r.leases, key)
		}
	}
}

// window returns the key's current 60-second window, starting a new one when
// the last has run out. Callers hold r.mu.
func (r *RateLimiter) window(key string, now time.Time) (w *windowState, resetSeconds int) {
	return r.windowFor(key, windowDuration, now)
}

func localWindowKey(key string, dur time.Duration) string {
	if dur <= 0 || dur == windowDuration {
		return key
	}
	return key + ":w" + strconv.FormatInt(int64(dur/time.Second), 10)
}

func (r *RateLimiter) windowFor(key string, dur time.Duration, now time.Time) (w *windowState, resetSeconds int) {
	if dur <= 0 {
		dur = windowDuration
	}
	mapKey := localWindowKey(key, dur)
	w, ok := r.windows[mapKey]
	if !ok {
		w = &windowState{windowStart: now, duration: dur}
		r.windows[mapKey] = w
	}

	elapsed := now.Sub(w.windowStart)
	if w.duration != dur || elapsed >= dur {
		w.count = 0
		w.windowStart = now
		w.duration = dur
		elapsed = 0
	}

	// Rounded up: a client that waits this long, as Retry-After tells it to,
	// must land in the next window. Truncating sent it back a fraction of a
	// second before the reset, to be refused again.
	resetSeconds = int(math.Ceil((dur - elapsed).Seconds()))
	if resetSeconds < 1 {
		resetSeconds = 1
	}
	return w, resetSeconds
}

func remainingUnder(limit int, count int64) int {
	remaining := int(int64(limit) - count)
	if remaining < 0 {
		remaining = 0
	}
	return remaining
}

// Allow checks whether a request is allowed under the given RPM limit.
// Returns (allowed, remaining, resetSeconds).
func (r *RateLimiter) Allow(key string, limit int) (bool, int, int) {
	now := time.Now()

	r.mu.Lock()
	defer r.mu.Unlock()

	w, resetSeconds := r.window(key, now)
	if w.count >= int64(limit) {
		return false, 0, resetSeconds
	}

	w.count++
	return true, remainingUnder(limit, w.count), resetSeconds
}

// AllowTokens reports whether the key's token window still has budget.
func (r *RateLimiter) AllowTokens(key string, limit int) (bool, int, int) {
	now := time.Now()

	r.mu.Lock()
	defer r.mu.Unlock()

	w, resetSeconds := r.window(key, now)
	if w.count >= int64(limit) {
		return false, 0, resetSeconds
	}
	return true, remainingUnder(limit, w.count), resetSeconds
}

// AddTokens charges tokens against the key's token window.
func (r *RateLimiter) AddTokens(key string, tokens int) {
	if tokens <= 0 {
		return
	}
	now := time.Now()

	r.mu.Lock()
	defer r.mu.Unlock()

	w, _ := r.window(key, now)
	w.count += int64(tokens)
}

// AllowN admits a request only when every check fits under its limit (strict:
// count < limit and count + cost <= limit), and then adds each check's cost
// (redisstate.MultiLimiter). A refused request adds nothing. Window is the
// decision's time, which Settle reads back to leave a counter whose window has
// rolled since alone.
func (r *RateLimiter) AllowN(checks []redisstate.LimitCheck) redisstate.LimitDecision {
	now := time.Now()
	if len(checks) == 0 {
		return redisstate.LimitDecision{Allowed: true, Refused: -1, Window: now.UnixNano()}
	}

	r.mu.Lock()
	defer r.mu.Unlock()

	for i := range checks {
		dur := time.Duration(checks[i].EffectiveWindowSeconds()) * time.Second
		w, reset := r.windowFor(checks[i].Key, dur, now)
		checks[i].ResetSeconds = reset
		if w.count >= checks[i].Limit || (checks[i].Strict && checks[i].Cost > 0 && w.count+checks[i].Cost > checks[i].Limit) {
			rem := checks[i].Limit - w.count
			if rem < 0 {
				rem = 0
			}
			checks[i].Remaining = rem
			return redisstate.LimitDecision{Refused: i, Window: now.UnixNano()}
		}
	}
	for i := range checks {
		dur := time.Duration(checks[i].EffectiveWindowSeconds()) * time.Second
		w := r.windows[localWindowKey(checks[i].Key, dur)]
		w.count += checks[i].Cost
		checks[i].Remaining = checks[i].Limit - w.count
		if checks[i].Remaining < 0 {
			checks[i].Remaining = 0
		}
	}
	return redisstate.LimitDecision{Allowed: true, Refused: -1, Window: now.UnixNano()}
}

// ReadCounters returns the current count for each query without mutating any
// window state (redisstate.UsageReader).
func (r *RateLimiter) ReadCounters(ctx context.Context, queries []redisstate.CounterQuery) ([]int64, error) {
	counts, _, err := r.ReadCountersWithReset(ctx, queries, nil)
	return counts, err
}

// ReadCountersWithReset returns the current count and remaining window seconds
// for each query without mutating any window state (redisstate.CounterResetReader).
func (r *RateLimiter) ReadCountersWithReset(_ context.Context, queries []redisstate.CounterQuery, _ []int64) ([]int64, []int, error) {
	if len(queries) == 0 {
		return nil, nil, nil
	}
	now := time.Now()
	out := make([]int64, len(queries))
	resets := make([]int, len(queries))

	r.mu.Lock()
	defer r.mu.Unlock()

	for i, q := range queries {
		dur := windowDuration
		if q.WindowSeconds > 0 {
			dur = time.Duration(q.WindowSeconds) * time.Second
		}
		w, ok := r.windows[localWindowKey(q.Key, dur)]
		if !ok {
			continue
		}
		elapsed := now.Sub(w.windowStart)
		if elapsed < dur {
			out[i] = w.count
			resetSec := int(math.Ceil((dur - elapsed).Seconds()))
			if resetSec < 1 {
				resetSec = 1
			}
			resets[i] = resetSec
		}
	}
	return out, resets, nil
}

// Settle adds delta to each key's counter, never below 0, when the key's
// window is still the one AllowN added to at d.Window (a time in UnixNano).
func (r *RateLimiter) Settle(keys []string, d redisstate.LimitDecision, delta int64) {
	if delta == 0 {
		return
	}
	at := time.Unix(0, d.Window)

	r.mu.Lock()
	defer r.mu.Unlock()

	for _, key := range keys {
		w, ok := r.windows[key]
		if !ok || w.windowStart.After(at) {
			continue // the window rolled: the reservation went with it
		}
		w.count += delta
		if w.count < 0 {
			w.count = 0
		}
	}
}
