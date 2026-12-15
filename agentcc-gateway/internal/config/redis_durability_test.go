package config

import (
	"os"
	"path/filepath"
	"testing"
)

func TestRedisRequireDurable_DefaultsFalseAndHonorsEnvAndYAML(t *testing.T) {
	t.Setenv("AGENTCC_REDIS_REQUIRE_DURABLE", "")
	cfg, err := Load("")
	if err != nil {
		t.Fatalf("Load default: %v", err)
	}
	if cfg.Redis.RequireDurable {
		t.Fatalf("RequireDurable default must be false")
	}

	t.Setenv("AGENTCC_REDIS_REQUIRE_DURABLE", "true")
	cfgEnv, err := Load("")
	if err != nil {
		t.Fatalf("Load with env: %v", err)
	}
	if !cfgEnv.Redis.RequireDurable {
		t.Fatalf("AGENTCC_REDIS_REQUIRE_DURABLE=true should set RequireDurable=true")
	}

	t.Setenv("AGENTCC_REDIS_REQUIRE_DURABLE", "")
	p := filepath.Join(t.TempDir(), "gateway.yaml")
	if err := os.WriteFile(p, []byte("redis:\n  enabled: true\n  address: localhost:6379\n  require_durable: true\n"), 0o600); err != nil {
		t.Fatalf("write yaml: %v", err)
	}
	cfgYAML, err := Load(p)
	if err != nil {
		t.Fatalf("Load yaml: %v", err)
	}
	if !cfgYAML.Redis.RequireDurable {
		t.Fatalf("yaml require_durable: true should set RequireDurable=true")
	}
}
