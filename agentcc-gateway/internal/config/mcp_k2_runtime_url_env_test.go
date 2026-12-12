package config

import (
	"strings"
	"testing"
)

const k2RuntimeURLEnv = "AGENTCC_MCP_K2_RUNTIME_URL"

func TestK2RuntimeURLEnvironmentSetsTheVendorsKey(t *testing.T) {
	t.Setenv(k2RuntimeURLEnv, "https://runtime.example.test")
	cfg := DefaultConfig()
	loadFromEnv(cfg)
	if got := cfg.MCP.Vendors.K2RuntimeURL; got != "https://runtime.example.test" {
		t.Fatalf("k2_runtime_url = %q, want the environment value", got)
	}
}

func TestK2RuntimeURLEnvironmentOverridesYAML(t *testing.T) {
	t.Setenv(k2RuntimeURLEnv, "https://env.example.test")
	cfg := DefaultConfig()
	cfg.MCP.Vendors.K2RuntimeURL = "https://yaml.example.test"
	loadFromEnv(cfg)
	if got := cfg.MCP.Vendors.K2RuntimeURL; got != "https://env.example.test" {
		t.Fatalf("k2_runtime_url = %q, want the environment value", got)
	}
}

func TestK2RuntimeURLUnsetKeepsYAML(t *testing.T) {
	t.Setenv(k2RuntimeURLEnv, "")
	cfg := DefaultConfig()
	cfg.MCP.Vendors.K2RuntimeURL = "https://yaml.example.test"
	loadFromEnv(cfg)
	if got := cfg.MCP.Vendors.K2RuntimeURL; got != "https://yaml.example.test" {
		t.Fatalf("k2_runtime_url = %q, want the YAML value kept", got)
	}
}

func TestK2RuntimeURLFromEnvironmentIsValidatedLikeTheYAMLKey(t *testing.T) {
	for _, bad := range []string{"agentcc-connectors:8090", "ftp://runtime.example.test", "runtime"} {
		t.Run(bad, func(t *testing.T) {
			t.Setenv(k2RuntimeURLEnv, bad)
			cfg := DefaultConfig()
			loadFromEnv(cfg)
			if err := cfg.Validate(); err == nil || !strings.Contains(err.Error(), "mcp.vendors.k2_runtime_url") {
				t.Fatalf("%q: Validate() = %v, want a refusal naming mcp.vendors.k2_runtime_url", bad, err)
			}
		})
	}
}
