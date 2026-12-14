package main

// When the gateway keeps budgets and rate counters in memory (no Redis
// configured, or Redis failed its start-up check), it says so once at start
// in plain words, and never names the Redis address, password or URL.

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

const memoryWarning = "Budgets and rate limits are kept in memory: they reset when the gateway restarts and are not shared between replicas. Set AGENTCC_REDIS_ADDRESS to keep them."

const (
	syntheticRedisAddress  = "10.20.30.40:6390"
	syntheticRedisPassword = "synthetic-redis-password"
)

// captureStartLog runs fn with the default logger writing to a buffer.
func captureStartLog(t *testing.T, fn func()) string {
	t.Helper()
	var buf bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(previous) })
	fn()
	return buf.String()
}

func redisConfig(enabled bool) *config.Config {
	cfg := config.DefaultConfig()
	cfg.Redis.Enabled = enabled
	if enabled {
		cfg.Redis.Address = syntheticRedisAddress
		cfg.Redis.Password = syntheticRedisPassword
	}
	return cfg
}

func assertNoRedisSecrets(t *testing.T, log string) {
	t.Helper()
	for _, secret := range []string{syntheticRedisAddress, "10.20.30.40", "6390", syntheticRedisPassword, "redis://"} {
		if strings.Contains(log, secret) {
			t.Errorf("the start-up log carries %q:\n%s", secret, log)
		}
	}
}

func TestNoRedisLogsOneMemoryWarning(t *testing.T) {
	var client *redisstate.Client
	log := captureStartLog(t, func() {
		client, _ = connectRedisState(redisConfig(false), func(redisstate.Config) (*redisstate.Client, error) {
			t.Fatal("no Redis is configured, and a connection was tried")
			return nil, nil
		})
	})
	if client != nil {
		t.Fatal("a client with no Redis configured")
	}
	if n := strings.Count(log, memoryWarning); n != 1 {
		t.Fatalf("the memory warning appears %d times, want once:\n%s", n, log)
	}
	if !strings.Contains(log, "level=WARN") {
		t.Errorf("the memory warning is not a warning:\n%s", log)
	}
}

func TestAFailedRedisCheckWarnsWithoutTheAddress(t *testing.T) {
	failed := errors.New("redis ping: dial tcp " + syntheticRedisAddress + ": connect: connection refused (redis://:" + syntheticRedisPassword + "@" + syntheticRedisAddress + ")")
	var client *redisstate.Client
	var err error
	log := captureStartLog(t, func() {
		client, err = connectRedisState(redisConfig(true), func(redisstate.Config) (*redisstate.Client, error) {
			return nil, failed
		})
	})
	if client != nil || err != nil {
		t.Fatalf("a self-hosted gateway runs on in memory after a failed check: client %v, err %v", client, err)
	}
	if n := strings.Count(log, memoryWarning); n != 1 {
		t.Fatalf("the memory warning appears %d times, want once:\n%s", n, log)
	}
	assertNoRedisSecrets(t, log)
}

func TestWithRedisThereIsNoMemoryWarning(t *testing.T) {
	connected := &redisstate.Client{}
	var client *redisstate.Client
	log := captureStartLog(t, func() {
		client, _ = connectRedisState(redisConfig(true), func(c redisstate.Config) (*redisstate.Client, error) {
			if c.Address != syntheticRedisAddress || c.Password != syntheticRedisPassword {
				t.Errorf("connected with %q, want the configured address and password", c.Address)
			}
			return connected, nil
		})
	})
	if client != connected {
		t.Fatal("the connected client was not returned")
	}
	if strings.Contains(log, memoryWarning) {
		t.Fatalf("a memory warning with Redis connected:\n%s", log)
	}
}

// A hosted gateway does not fall back: a failed check is returned, and main
// stops it.
func TestAHostedGatewayGetsTheFailedCheckBack(t *testing.T) {
	for _, name := range []string{"AGENTCC_ADMIN_TOKEN", "AGENTCC_INTERNAL_API_KEY", "AGENTCC_WEBHOOK_SECRET", "AGENTCC_REDIS_PASSWORD"} {
		t.Setenv(name, processSecret(t))
	}
	t.Setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
	t.Setenv("AGENTCC_HOSTED_ONEKEY_ACTIVATION", "")
	t.Setenv("AGENTCC_CONTROL_PLANE_URL", "http://backend:8000")
	t.Setenv("AGENTCC_REDIS_ADDRESS", syntheticRedisAddress)
	t.Setenv("AGENTCC_TRUSTED_PROXY_CIDR", "192.0.2.10/32")
	cfg, err := config.Load(filepath.Join(onekeyRoot, "agentcc-gateway", "config.hosted.example.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	if !cfg.IsHosted() {
		t.Fatal("the shipped hosted configuration did not load as hosted")
	}
	log := captureStartLog(t, func() {
		_, err = connectRedisState(cfg, func(redisstate.Config) (*redisstate.Client, error) {
			return nil, errors.New("redis ping: dial tcp " + syntheticRedisAddress + ": i/o timeout")
		})
	})
	if err == nil {
		t.Fatal("a hosted gateway's failed Redis check was not returned")
	}
	if strings.Contains(log, memoryWarning) {
		t.Fatalf("a hosted gateway was told it runs in memory:\n%s", log)
	}
}

// The start-up durability probe fails closed only under require_durable: no
// shared Redis is refused then, and a store that evicts or keeps only RDB
// snapshots is refused then too, while without the flag each only warns.
func TestProbeSharedRedisDurability_RequireDurableFlag(t *testing.T) {
	ctx := context.Background()
	cfgOff := &config.Config{}
	report, err := probeSharedRedisDurability(ctx, cfgOff, nil, false)
	if err != nil || report != nil {
		t.Fatalf("no redis with flag off = (%v, %v), want (nil, nil)", report, err)
	}
	if _, err := probeSharedRedisDurability(ctx, cfgOff, nil, true); err == nil {
		t.Fatal("no redis with requireDurable=true must refuse to start")
	}

	probe := func(t *testing.T, addr string, requireDurable bool) (*redisstate.DurabilityReport, error) {
		t.Helper()
		cfg := &config.Config{Redis: config.RedisStateConfig{Enabled: true, Address: addr, Timeout: 3 * time.Second}}
		rc, err := redisstate.NewClient(redisstate.Config{Address: addr, Timeout: 3 * time.Second})
		if err != nil {
			t.Fatalf("connect %s: %v", addr, err)
		}
		defer rc.Close()
		return probeSharedRedisDurability(ctx, cfg, rc, requireDurable)
	}
	if addr := os.Getenv("TEST_REDIS_LRU_ADDR"); addr != "" {
		st, err := probe(t, addr, false)
		if err != nil || st == nil || st.Status != redisstate.DurabilityUnsafeEviction {
			t.Fatalf("unsafe redis, flag off = (%+v, %v)", st, err)
		}
		if _, err := probe(t, addr, true); err == nil {
			t.Fatal("unsafe redis with requireDurable=true must refuse to start")
		}
	}
	if addr := os.Getenv("TEST_REDIS_RDB_ONLY_ADDR"); addr != "" {
		st, err := probe(t, addr, false)
		if err != nil || st == nil || st.Status != redisstate.DurabilitySnapshotOnly || st.Durable {
			t.Fatalf("snapshot_only redis, flag off = (%+v, %v)", st, err)
		}
		if _, err := probe(t, addr, true); err == nil {
			t.Fatal("snapshot_only redis with requireDurable=true must refuse to start")
		}
	}
	if addr := os.Getenv("TEST_REDIS_DURABLE_ADDR"); addr != "" {
		st, err := probe(t, addr, true)
		if err != nil || st == nil || st.Status != redisstate.DurabilityDurable || !st.Durable {
			t.Fatalf("durable redis with requireDurable=true = (%+v, %v)", st, err)
		}
	}
}
