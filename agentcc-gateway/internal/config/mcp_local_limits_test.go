package config

import (
	"strings"
	"testing"
)

func TestMCPLocalLimits(t *testing.T) {
	if DefaultConfig().MCP.RateLimit.Local {
		t.Fatal("on by default: several gateways without Redis would each count for themselves")
	}
	for value, want := range map[string]bool{"true": true, "1": true, "false": false, "": false} {
		t.Setenv("AGENTCC_MCP_LOCAL_LIMITS", value)
		cfg := DefaultConfig()
		loadFromEnv(cfg)
		if cfg.MCP.RateLimit.Local != want {
			t.Errorf("AGENTCC_MCP_LOCAL_LIMITS=%q sets %v, want %v", value, cfg.MCP.RateLimit.Local, want)
		}
	}
	cfg := DefaultConfig()
	cfg.MCP.RateLimit.Local = true
	if err := cfg.Validate(); err != nil {
		t.Fatalf("the only gateway: %v", err)
	}
	cfg.MCP.RateLimit.Replicas = 2
	if err := cfg.Validate(); err == nil || !strings.Contains(err.Error(), "mcp.ratelimit.local") {
		t.Fatalf("local limits on one of two gateways: %v, want an error that names mcp.ratelimit.local", err)
	}
	cfg.Redis.Enabled, cfg.Redis.Address = true, "redis:6379"
	if err := cfg.Validate(); err != nil {
		t.Fatalf("two gateways that share limits over Redis: %v", err)
	}
}
