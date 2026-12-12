package main

import (
	"bytes"
	"context"
	"log/slog"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// FA-3 follow-up: a grant's counter has no TTL, so only an allkeys-* policy
// can evict it.
func TestGrantCountersEvictableOnlyUnderAllkeysPolicies(t *testing.T) {
	for policy, want := range map[string]bool{
		"allkeys-lru": true, "allkeys-lfu": true, "allkeys-random": true,
		"noeviction": false, "volatile-lru": false, "volatile-lfu": false,
		"volatile-random": false, "volatile-ttl": false, "": false,
	} {
		if got := grantCountersEvictable(policy); got != want {
			t.Errorf("grantCountersEvictable(%q) = %v, want %v", policy, got, want)
		}
	}
}

// With the budget Redis on an allkeys-* policy, wiring the scoped key budgets
// logs one start-up warning; with noeviction or volatile-* it logs none.
func TestKeyScopeWarnsWhenRedisCanEvictGrantCounters(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("skipping: TEST_REDIS_ADDR is not set")
	}
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, Timeout: time.Second})
	if err != nil {
		t.Skipf("skipping: Redis not available at %s: %v", addr, err)
	}
	ctx := context.Background()
	rdb := client.Redis()
	was, err := rdb.ConfigGet(ctx, "maxmemory-policy").Result()
	if err != nil || was["maxmemory-policy"] == "" {
		t.Skipf("skipping: CONFIG GET is not allowed on the test Redis: %v", err)
	}
	t.Cleanup(func() {
		rdb.ConfigSet(context.Background(), "maxmemory-policy", was["maxmemory-policy"])
		client.Close()
	})

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	store := auth.NewKeyStore(cfg.Auth)
	for policy, warns := range map[string]bool{
		"allkeys-lru": true, "noeviction": false, "volatile-lru": false,
	} {
		if err := rdb.ConfigSet(ctx, "maxmemory-policy", policy).Err(); err != nil {
			t.Skipf("skipping: CONFIG SET is not allowed on the test Redis: %v", err)
		}
		var logs bytes.Buffer
		prev := slog.Default()
		slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
		err := initKeyScope(&wiringDeps{cfg: cfg, keyStore: store, redis: client})
		slog.SetDefault(prev)
		if err != nil {
			t.Fatal(err)
		}
		if got := strings.Contains(logs.String(), "can evict grant counters"); got != warns {
			t.Errorf("maxmemory-policy %s: warned=%v, want %v; logs: %s", policy, got, warns, logs.String())
		}
	}
}
