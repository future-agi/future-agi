package server

import (
	"context"
	"log/slog"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// warnIfRedisEvicts logs a warning when Redis is configured to evict keys. State
// the gateway keeps there (batches: which items were already sent) must not be
// evicted, or an item could be sent upstream twice. CONFIG may be denied by
// managed Redis; only a confirmed unsafe policy warns, and startup does not
// require administrative Redis privileges.
func warnIfRedisEvicts(client *redisstate.Client, feature string) {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	var policy map[string]string
	_ = client.Do(func(c redis.UniversalClient) error {
		var err error
		policy, err = c.ConfigGet(ctx, "maxmemory-policy").Result()
		return err
	})
	if p := policy["maxmemory-policy"]; p != "" && p != "noeviction" {
		slog.Warn(feature + " Redis should use maxmemory-policy noeviction")
	}
}
