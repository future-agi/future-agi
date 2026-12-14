package main

import (
	"context"
	"os"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

func TestInitSharedRedisState_RequireDurableFlag(t *testing.T) {
	// When Redis is disabled: flag off succeeds, flag on refuses to start.
	cfgOff := &config.Config{}
	state, err := initSharedRedisState(context.Background(), cfgOff, false, redisstate.NewClient)
	if err != nil {
		t.Fatalf("disabled redis with flag off should succeed: %v", err)
	}
	if state.client != nil || state.durability != nil {
		t.Fatalf("expected nil client and durability when redis disabled")
	}
	if _, err := initSharedRedisState(context.Background(), cfgOff, true, redisstate.NewClient); err == nil {
		t.Fatalf("disabled redis with requireDurable=true must refuse to start")
	}

	// Real Redis container startup enforcement when env vars are provided.
	if lruAddr := os.Getenv("TEST_REDIS_LRU_ADDR"); lruAddr != "" {
		cfg := &config.Config{
			Redis: config.RedisStateConfig{Enabled: true, Address: lruAddr, Timeout: 3 * time.Second},
		}
		// Flag off only warns and starts normally.
		st, err := initSharedRedisState(context.Background(), cfg, false, redisstate.NewClient)
		if err != nil {
			t.Fatalf("unsafe redis with requireDurable=false should only warn, got err: %v", err)
		}
		if st.durability == nil || st.durability.Status != redisstate.DurabilityUnsafeEviction {
			t.Fatalf("unexpected durability report: %+v", st.durability)
		}
		_ = st.client.Close()

		// Flag on refuses to start.
		if _, err := initSharedRedisState(context.Background(), cfg, true, redisstate.NewClient); err == nil {
			t.Fatalf("unsafe redis with requireDurable=true must refuse to start")
		}
	}

	if rdbAddr := os.Getenv("TEST_REDIS_RDB_ONLY_ADDR"); rdbAddr != "" {
		cfg := &config.Config{
			Redis: config.RedisStateConfig{Enabled: true, Address: rdbAddr, Timeout: 3 * time.Second},
		}
		st, err := initSharedRedisState(context.Background(), cfg, false, redisstate.NewClient)
		if err != nil {
			t.Fatalf("snapshot_only redis with requireDurable=false should only warn: %v", err)
		}
		if st.durability == nil || st.durability.Status != redisstate.DurabilitySnapshotOnly || st.durability.Durable {
			t.Fatalf("snapshot_only must not be marked durable: %+v", st.durability)
		}
		_ = st.client.Close()

		if _, err := initSharedRedisState(context.Background(), cfg, true, redisstate.NewClient); err == nil {
			t.Fatalf("snapshot_only redis with requireDurable=true must refuse to start")
		}
	}

	if durableAddr := os.Getenv("TEST_REDIS_DURABLE_ADDR"); durableAddr != "" {
		cfg := &config.Config{
			Redis: config.RedisStateConfig{Enabled: true, Address: durableAddr, Timeout: 3 * time.Second},
		}
		st, err := initSharedRedisState(context.Background(), cfg, true, redisstate.NewClient)
		if err != nil {
			t.Fatalf("durable redis with requireDurable=true must start: %v", err)
		}
		if st.durability == nil || st.durability.Status != redisstate.DurabilityDurable || !st.durability.Durable {
			t.Fatalf("expected durable report: %+v", st.durability)
		}
		_ = st.client.Close()
	}
}
