package config

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestRedisFileTTLConfigAndEnvOverride(t *testing.T) {
	dir := t.TempDir()
	cfgPath := filepath.Join(dir, "config.yaml")
	if err := os.WriteFile(cfgPath, []byte("redis:\n  enabled: true\n  address: 127.0.0.1:6379\n  file_ttl: 48h\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	cfg, err := Load(cfgPath)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.Redis.FileTTL != 48*time.Hour {
		t.Fatalf("YAML FileTTL = %v, want 48h", cfg.Redis.FileTTL)
	}

	t.Setenv("AGENTCC_REDIS_FILE_TTL", "12h")
	cfgEnv, err := Load(cfgPath)
	if err != nil {
		t.Fatalf("Load with env: %v", err)
	}
	if cfgEnv.Redis.FileTTL != 12*time.Hour {
		t.Fatalf("env FileTTL = %v, want 12h", cfgEnv.Redis.FileTTL)
	}
}
