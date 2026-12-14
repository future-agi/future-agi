package server

import (
	"context"
	"log/slog"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// warnIfRedisEvicts logs a warning when the shared Redis runs an evicting
// maxmemory-policy, under which it may drop the keys store keeps there (a
// scheduled job, for one, would vanish). It only warns: the gateway's startup
// durability check decides whether such a Redis is refused.
func warnIfRedisEvicts(client *redisstate.Client, store string) {
	if client == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	report := redisstate.ProbeDurability(ctx, client, []string{store})
	if report.Status == redisstate.DurabilityUnsafeEviction {
		slog.Warn("redis may evict this store's keys; set maxmemory-policy to noeviction",
			"store", store,
			"maxmemory_policy", report.MaxMemoryPolicy,
		)
	}
}
