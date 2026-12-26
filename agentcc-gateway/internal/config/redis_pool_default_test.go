package config

import (
	"os"
	"path/filepath"
	"testing"
)

func TestRedisPoolSizeDefaultsFromHostAndEnvOverride(t *testing.T) {
	dir := t.TempDir()
	cfgPath := filepath.Join(dir, "config.yaml")
	if err := os.WriteFile(cfgPath, []byte("redis:\n  enabled: true\n  address: 127.0.0.1:6379\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("AGENTCC_REDIS_POOL_SIZE", "")
	cfg, err := Load(cfgPath)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	want := DefaultRedisPoolSize()
	if cfg.Redis.PoolSize != want || want < 64 {
		t.Fatalf("redis.pool_size = %d, want %d (>=64)", cfg.Redis.PoolSize, want)
	}

	t.Setenv("AGENTCC_REDIS_POOL_SIZE", "320")
	cfg2, err := Load(cfgPath)
	if err != nil {
		t.Fatalf("Load with env: %v", err)
	}
	if cfg2.Redis.PoolSize != 320 {
		t.Fatalf("redis.pool_size = %d, want 320", cfg2.Redis.PoolSize)
	}
}
