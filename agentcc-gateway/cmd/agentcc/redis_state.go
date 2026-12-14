package main

import (
	"context"
	"errors"
	"log/slog"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// redisStateMemoryWarning is the start-up warning of a gateway that keeps its
// budgets and rate counters in memory. It names no address, password or URL.
const redisStateMemoryWarning = "Budgets and rate limits are kept in memory: they reset when the gateway restarts and are not shared between replicas. Set AGENTCC_REDIS_ADDRESS to keep them."

// connectRedisState returns the shared Redis client for budgets, rate limits,
// credits and the cluster, connecting with connect (redisstate.NewClient).
// Without one (no Redis configured, or its start-up check failed) it returns
// nil and logs redisStateMemoryWarning once. The check's error is never
// logged: its text can carry the address. A hosted gateway does not fall
// back: its failed check is returned for main to stop on.
func connectRedisState(cfg *config.Config, connect func(redisstate.Config) (*redisstate.Client, error)) (*redisstate.Client, error) {
	if !cfg.Redis.Enabled {
		slog.Warn(redisStateMemoryWarning, "redis", "not configured")
		return nil, nil
	}
	rc, err := connect(redisstate.Config{
		Address:  cfg.Redis.Address,
		Password: cfg.Redis.Password,
		DB:       cfg.Redis.DB,
		PoolSize: cfg.Redis.PoolSize,
		Timeout:  cfg.Redis.Timeout,
	})
	if err != nil {
		if cfg.IsHosted() {
			return nil, err
		}
		slog.Warn(redisStateMemoryWarning, "redis", "start-up check failed")
		return nil, nil
	}
	return rc, nil
}

// probeSharedRedisDurability runs the one start-up durability probe of the
// shared Redis state store (budgets, credits, rate limits, run charges,
// batches and, with video on, video jobs), logs its classification once
// naming each dependent store, and returns the report for the metrics and
// /readyz. It returns an error only when requireDurable is set
// (redis.require_durable, AGENTCC_REDIS_REQUIRE_DURABLE or
// --require-durable-state-store) and the store is not durable: no Redis at
// all, a client that did not connect at start (reported as unknown), or one
// without noeviction and AOF. The error never names the address.
func probeSharedRedisDurability(ctx context.Context, cfg *config.Config, rc *redisstate.Client, requireDurable bool) (*redisstate.DurabilityReport, error) {
	stores := redisstate.DependentStores(cfg.Video.Enabled)
	if rc == nil {
		if requireDurable {
			return nil, errors.New("durable Redis state store required, but no shared Redis is connected (redis.enabled is false or its start-up check failed)")
		}
		return nil, nil
	}
	report := redisstate.ProbeDurability(ctx, rc, stores)
	redisstate.LogDurability(report)
	if err := redisstate.EnforceDurability(report, requireDurable); err != nil {
		return nil, err
	}
	return &report, nil
}
