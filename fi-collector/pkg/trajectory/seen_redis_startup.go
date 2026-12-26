package trajectory

import (
	"context"
	"errors"
	"log/slog"
	"math"
	"strconv"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"
)

var (
	errSeenRedisMaxmemoryUnset = errors.New("redis_maxmemory_unset: set Redis maxmemory or FI_TRAJECTORY_SEEN_REDIS_MAX_MB before enabling shared dedup")
	errSeenRedisMemoryUnknown  = errors.New("redis_memory_unavailable: incomplete or invalid Redis memory metadata")
	errSeenRedisAllkeysPolicy  = errors.New("redis_allkeys_eviction: shared dedup requires an eviction policy that does not evict arbitrary keys")
)

// Give a refresh its own short-lived connection rather than changing the shared
// auth/billing client's timeouts or relying on its retries. There is at most
// one INFO refresh per store per TTL, and no background sampler to shut down.
func (s *SeenStore) probeClient(ctx context.Context) *redis.Client {
	opts := *s.rdb.Options()
	deadline, _ := ctx.Deadline()
	remaining := max(time.Nanosecond, time.Until(deadline))
	opts.ContextTimeoutEnabled = true
	opts.MaxRetries = -1
	opts.ReadTimeout, opts.WriteTimeout, opts.DialTimeout = remaining, remaining, remaining
	// Regenerate go-redis's default dialer with this deadline (including TLS).
	opts.Dialer = nil
	opts.MinIdleConns = 0
	// No idle prefill or pool dial-error retry loop on a single failed dial.
	opts.PoolSize = 4
	return redis.NewClient(&opts)
}

// CheckRedisBudgetAtStartup is called before starting the collector's dedup gate.
func (s *SeenStore) CheckRedisBudgetAtStartup(ctx context.Context, log *slog.Logger) error {
	if s.rdb == nil {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	client := s.probeClient(ctx)
	defer client.Close()
	settings, err := client.ConfigGet(ctx, "maxmemory*").Result()
	var maxMem int64
	policy := settings["maxmemory-policy"]
	if err == nil {
		maxMem, err = nonnegative(settings["maxmemory"])
		if err == nil {
			err = allowedPolicy(policy)
		}
	} else {
		// Only a denied/unavailable CONFIG command allows fallback. A successful
		// but incomplete CONFIG or malformed wire response is not affirmative evidence.
		var serverErr redis.Error
		if !errors.As(err, &serverErr) {
			return errSeenRedisMemoryUnknown
		}
		info, infoErr := client.Info(ctx, "memory").Result()
		if infoErr != nil {
			return errSeenRedisMemoryUnknown
		}
		_, maxMem, policy, err = memoryMetadata(info)
	}
	if err != nil {
		return err
	}
	if _, ok := s.effectiveLimit(maxMem); !ok {
		return errSeenRedisMaxmemoryUnset
	}
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if policy != "noeviction" && log != nil {
		log.Warn("trajectory Redis eviction can remove other expiring keys; the seen budget is not an eviction guarantee", "event", "trajectory_seen_redis_eviction_policy", "policy", policy)
	}
	return nil
}

func nonnegative(raw string) (int64, error) {
	n, err := strconv.ParseUint(raw, 10, 63)
	if err != nil {
		return 0, errSeenRedisMemoryUnknown
	}
	return int64(n), nil
}

func allowedPolicy(s string) error {
	switch s {
	case "noeviction", "volatile-lru", "volatile-lfu", "volatile-ttl", "volatile-random":
		return nil
	}
	if strings.HasPrefix(s, "allkeys-") {
		return errSeenRedisAllkeysPolicy
	}
	return errSeenRedisMemoryUnknown
}

func memoryMetadata(txt string) (used, maxMem int64, policy string, err error) {
	fields := make(map[string]string, 3)
	for _, line := range strings.Split(txt, "\n") {
		k, v, ok := strings.Cut(strings.TrimSuffix(line, "\r"), ":")
		if !ok {
			continue
		}
		switch k {
		case "used_memory", "maxmemory", "maxmemory_policy":
			if _, dup := fields[k]; dup {
				return 0, 0, "", errSeenRedisMemoryUnknown
			}
			fields[k] = v
		}
	}
	if used, err = nonnegative(fields["used_memory"]); err != nil {
		return
	}
	if maxMem, err = nonnegative(fields["maxmemory"]); err != nil {
		return
	}
	policy = fields["maxmemory_policy"]
	err = allowedPolicy(policy)
	return
}

func parseRedisInfoMemory(txt string) (int64, int64, error) {
	used, maxMem, _, err := memoryMetadata(txt)
	return used, maxMem, err
}

func redisInfoMemory(ctx context.Context, rdb *redis.Client) (int64, int64, error) {
	txt, err := rdb.Info(ctx, "memory").Result()
	if err != nil {
		return 0, 0, err
	}
	return parseRedisInfoMemory(txt)
}

// A positive absolute cap can stand alone when Redis explicitly reports
// maxmemory=0. An absent/invalid denominator never means 'unlimited'.
func (s *SeenStore) effectiveLimit(maxMem int64) (int64, bool) {
	cap := s.maxBytes
	if maxMem < 0 || math.IsNaN(s.maxFrac) || s.maxFrac > 1 {
		return 0, false
	}
	if s.maxFrac > 0 {
		if maxMem == 0 {
			return cap, cap > 0
		}
		fraction := maxMem
		if s.maxFrac < 1 {
			fraction = int64(float64(maxMem) * s.maxFrac)
		}
		if fraction < 1 {
			return 0, false
		}
		if cap == 0 || fraction < cap {
			cap = fraction
		}
	}
	return cap, true
}

// seenReasonInstanceStop refuses the store's own writes while Redis
// used_memory is above the instance stop; dedup is then pass-through.
const seenReasonInstanceStop = "redis_instance_memory_over_stop"

// overInstanceStop reports whether Redis used_memory, which counts the whole
// instance (usage stream, metering and seen keys alike), is above the stop
// share of maxmemory. With maxmemory 0 there is no denominator and no
// maxmemory OOM for usage writes to hit, so the stop does not apply and the
// reservation ledger (with the required absolute cap) alone bounds the store.
func (s *SeenStore) overInstanceStop(used, maxMem int64) bool {
	return maxMem > 0 && float64(used) > s.stopFrac*float64(maxMem)
}

// sharedWriteLimit returns the cap for the writer's attributable reservation.
// It also refuses every shared write while the sampled instance used_memory is
// above the instance stop. The same deadline covers waiting, dialing and
// socket I/O. Failed refreshes replace prior successes. Only the seen store's
// own writes are refused here; usage and metering writes never pass through it.
func (s *SeenStore) sharedWriteLimit(ctx context.Context) (int64, bool) {
	pctx, cancel := context.WithTimeout(ctx, seenRedisTimeout)
	defer cancel()
	limit, reason := s.sampledLimit(pctx)
	if reason == "" {
		return limit, true
	}
	s.budgetSkips.Add(1)
	if reason == seenReasonInstanceStop {
		s.memStops.Add(1)
	}
	s.logRateLimited(reason, slog.LevelWarn, "trajectory_seen_redis_budget_exceeded", "reason", reason, "max_bytes", s.maxBytes, "max_fraction", s.maxFrac, "stop_fraction", s.stopFrac)
	return 0, false
}

func (s *SeenStore) sampledLimit(ctx context.Context) (int64, string) {
	const unavailable = "redis_memory_sample_unavailable"
	select {
	case s.memGate <- struct{}{}:
		defer func() { <-s.memGate }()
	case <-ctx.Done():
		return 0, unavailable
	}
	if ctx.Err() != nil {
		return 0, unavailable
	}
	now := s.now()
	if age := now.Sub(s.memAt); !s.memValid || age >= seenMemProbeTTL || age < 0 {
		s.memAt, s.memValid = now, true
		used, maxMem, err := s.memProbe(ctx)
		cap, ok := s.effectiveLimit(maxMem)
		switch {
		case err != nil || ctx.Err() != nil || used < 0 || !ok:
			s.memCap, s.memReason = 0, unavailable
			s.probeErrs.Add(1)
		case s.overInstanceStop(used, maxMem):
			// Decided from this cached sample: no extra INFO per event.
			s.memCap, s.memReason = 0, seenReasonInstanceStop
		default:
			s.memCap, s.memReason = cap, ""
		}
	}
	if ctx.Err() != nil {
		return 0, unavailable
	}
	if age := s.now().Sub(s.memAt); s.memReason == "" && (age >= seenMemProbeMaxAge || age < 0) {
		return 0, "redis_memory_sample_stale"
	}
	return s.memCap, s.memReason
}
