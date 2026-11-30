package trajectory

import (
	"context"
	"errors"
	"log/slog"
	"strconv"
	"strings"
	"time"
)

var (
	errSeenRedisMaxmemoryUnset = errors.New("redis_maxmemory_unset: set Redis maxmemory or FI_TRAJECTORY_SEEN_REDIS_MAX_MB before enabling shared dedup")
	errSeenRedisMemoryUnknown  = errors.New("redis_memory_unavailable: cannot read Redis memory settings using CONFIG GET or INFO memory")
	errSeenRedisAllkeysPolicy  = errors.New("redis_allkeys_eviction: shared dedup requires an eviction policy that does not evict arbitrary keys")
)

// CheckRedisBudgetAtStartup is called before starting the collector's dedup
// gate. Local-only stores never consume Redis memory and need no budget.
func (s *SeenStore) CheckRedisBudgetAtStartup(ctx context.Context, log *slog.Logger) error {
	if s.rdb == nil {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()

	settings, err := s.rdb.ConfigGet(ctx, "maxmemory*").Result()
	if err != nil || settings["maxmemory"] == "" || settings["maxmemory-policy"] == "" {
		// Managed instances may disallow CONFIG. INFO reports the same settings.
		info, infoErr := s.rdb.Info(ctx, "memory").Result()
		if infoErr != nil {
			return errSeenRedisMemoryUnknown
		}
		settings = make(map[string]string, 2)
		for _, line := range strings.Split(info, "\n") {
			if key, value, ok := strings.Cut(strings.TrimSpace(line), ":"); ok && (key == "maxmemory" || key == "maxmemory_policy") {
				settings[strings.ReplaceAll(key, "_", "-")] = value
			}
		}
	}
	var maxmemory int64
	if raw := settings["maxmemory"]; raw != "" {
		maxmemory, err = strconv.ParseInt(raw, 10, 64)
		if err != nil || maxmemory < 0 {
			return errSeenRedisMemoryUnknown
		}
	}
	if maxmemory == 0 && s.maxBytes == 0 {
		return errSeenRedisMaxmemoryUnset
	}
	policy := settings["maxmemory-policy"]
	if strings.HasPrefix(policy, "allkeys-") {
		return errSeenRedisAllkeysPolicy
	}
	if policy != "" && policy != "noeviction" {
		log.Warn("trajectory Redis eviction can remove other expiring keys; the seen budget is not an eviction guarantee",
			"event", "trajectory_seen_redis_eviction_policy", "policy", policy)
	}
	return nil
}
