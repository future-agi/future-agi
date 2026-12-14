package main

import (
	"context"
	"fmt"
	"log/slog"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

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
	redisPrefix := cfg.Redis.Prefix
	if redisPrefix == "" {
		redisPrefix = "agentcc:"
	}
	stores := redisstate.DependentStores(cfg.Video.Enabled)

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
