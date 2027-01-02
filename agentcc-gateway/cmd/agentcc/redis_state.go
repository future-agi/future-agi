package main

import (
	"context"
	"fmt"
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

type sharedRedisState struct {
	client      *redisstate.Client
	budgetStore *redisstate.BudgetStore
	creditStore *redisstate.CreditStore
	durability  *redisstate.DurabilityReport
}

// initSharedRedisState creates the single shared Redis client used by the
// budget, credit, rate-limit, run-charge, batch (and optional video) stores,
// probes its eviction and persistence settings once, logs the result once, and
// fails closed only when requireDurable is set.
func initSharedRedisState(
	ctx context.Context,
	cfg *config.Config,
	requireDurable bool,
	dial func(redisstate.Config) (*redisstate.Client, error),
) (*sharedRedisState, error) {
	redisPrefix := redisKeyPrefix(cfg)
	stores := redisstate.DependentStoresWithBundle(cfg.Video.Enabled, cfg.OSSBundleActive())
	if cfg.IsHosted() && cfg.OSSBundleActive() {
		requireDurable = true
	}

	if !cfg.Redis.Enabled {
		if requireDurable {
			return nil, fmt.Errorf("durable Redis state store required for [%s], but redis.enabled is false", joinComma(stores))
		}
		return &sharedRedisState{}, nil
	}

	rc, err := dial(redisstate.Config{
		Address:  cfg.Redis.Address,
		Password: cfg.Redis.Password,
		DB:       cfg.Redis.DB,
		PoolSize: cfg.Redis.PoolSize,
		Timeout:  cfg.Redis.Timeout,
	})
	if err != nil {
		if requireDurable {
			return nil, fmt.Errorf("durable Redis state store required for [%s], but Redis connection failed: %w", joinComma(stores), err)
		}
		slog.Warn("redis state unavailable, running in single-instance mode", "error", err)
		return &sharedRedisState{}, nil
	}

	report := redisstate.ProbeDurability(ctx, rc, stores)
	redisstate.LogDurability(report)
	if err := redisstate.EnforceDurability(report, requireDurable); err != nil {
		_ = rc.Close()
		return nil, err
	}

	slog.Info("redis state enabled", "address", cfg.Redis.Address, "prefix", redisPrefix)
	return &sharedRedisState{
		client:      rc,
		budgetStore: redisstate.NewBudgetStore(rc, redisPrefix+"budget:"),
		creditStore: redisstate.NewCreditStore(rc, redisPrefix+"credits:"),
		durability:  &report,
	}, nil
}

func joinComma(items []string) string {
	if len(items) == 0 {
		return ""
	}
	out := items[0]
	for _, item := range items[1:] {
		out += "," + item
	}
	return out
}
