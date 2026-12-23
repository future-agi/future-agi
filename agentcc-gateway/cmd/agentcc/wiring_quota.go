package main

import (
	"context"
	"errors"
	"log/slog"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	quotaplugin "github.com/futureagi/agentcc-gateway/internal/plugins/quota"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/redis/go-redis/v9"
)

// newQuotaPlugin returns the plugin that refuses an organization whose usage is
// paused or whose free requests are used up, or nil without a Redis to read.
//
// The platform backend writes that state to its own Redis. redis.quota_url
// names it: with another database number, even on the same server, the gateway
// would find no pause at all and serve the organization. The plugin refuses
// requests while the Redis does not answer, so an outage at start is a warning.
func newQuotaPlugin(cfg *config.Config, shared *redisstate.Client) (*quotaplugin.Plugin, error) {
	if cfg.Redis.QuotaURL == "" {
		if shared == nil {
			return nil, nil
		}
		slog.Info("quota enforcement enabled", "redis", "shared")
		return quotaplugin.New(shared.Redis(), true), nil
	}

	opts, err := redis.ParseURL(cfg.Redis.QuotaURL)
	if err != nil {
		// Not err itself: it can quote the URL, and with it the password.
		return nil, errors.New("AGENTCC_QUOTA_REDIS_URL (redis.quota_url) must be a redis:// or rediss:// URL")
	}
	// The plugin's own short deadline must end a read that hangs.
	opts.ContextTimeoutEnabled = true
	client := redis.NewClient(opts)

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if err := client.Ping(ctx).Err(); err != nil {
		reason := "it cannot be reached"
		var reply redis.Error
		if errors.As(err, &reply) {
			reason = "it refused the password or the database number"
		}
		slog.Warn("requests are refused until the Redis of AGENTCC_QUOTA_REDIS_URL answers", "reason", reason)
	}
	slog.Info("quota enforcement enabled", "redis", "quota_url", "db", opts.DB)
	return quotaplugin.New(client, true), nil
}
