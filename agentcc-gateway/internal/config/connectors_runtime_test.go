package config

import (
	"strings"
	"testing"
)

const connectorsRuntimeEnv = "AGENTCC_CONNECTORS_RUNTIME_ADDR"

func TestLoad_ConnectorsRuntimeFromFileAndEnvironment(t *testing.T) {
	unsetEnv(t, connectorsRuntimeEnv)
	c, err := loadYAML(t, "mcp:\n  egress:\n    connectors_runtime: agentcc-connectors:8790\n")
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if got := c.MCP.Egress.ConnectorsRuntime; got != "agentcc-connectors:8790" {
		t.Errorf("connectors_runtime = %q", got)
	}
	if len(c.MCP.Egress.PrivateAllow) != 0 {
		t.Errorf("private_allow = %q, want none", c.MCP.Egress.PrivateAllow)
	}

	t.Setenv(connectorsRuntimeEnv, "other:9000")
	c, err = loadYAML(t, "mcp:\n  egress:\n    connectors_runtime: agentcc-connectors:8790\n")
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if got := c.MCP.Egress.ConnectorsRuntime; got != "other:9000" {
		t.Errorf("connectors_runtime = %q, want the environment's", got)
	}
	if len(c.MCP.Egress.PrivateAllow) != 0 {
		t.Errorf("the environment key reached private_allow: %q", c.MCP.Egress.PrivateAllow)
	}
}

func TestLoad_ConnectorsRuntimeUnsetByDefault(t *testing.T) {
	unsetEnv(t, connectorsRuntimeEnv)
	c, err := loadYAML(t, "")
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if c.MCP.Egress.ConnectorsRuntime != "" {
		t.Errorf("connectors_runtime = %q, want unset", c.MCP.Egress.ConnectorsRuntime)
	}
}

func TestLoad_ConnectorsRuntimeIsCheckedAsAHostAndPort(t *testing.T) {
	for _, bad := range []string{"169.254.169.254:80", "metadata.google.internal:80", "fd00:ec2::254", "10.0.0.0/8", "0.0.0.0/0",
		"http://runtime:8790", "runtime", "runtime:0", "runtime:70000", "runtime:8790/x", "user@runtime:8790", "a:1,b:2"} {
		t.Run(bad, func(t *testing.T) {
			t.Setenv(connectorsRuntimeEnv, bad)
			_, err := loadYAML(t, "")
			if err == nil {
				t.Fatalf("Load accepted %q from the environment", bad)
			}
			if !strings.Contains(err.Error(), "connectors_runtime") {
				t.Errorf("error %q does not name the key", err)
			}
		})
	}
}

// The hosted profile accepts the key, and still refuses any extra private_allow.
func TestHostedProfileAcceptsConnectorsRuntimeOnly(t *testing.T) {
	base := hostedFixture(t)
	withRuntime := strings.Replace(base, "mcp: {enabled: false}", "mcp: {enabled: false, egress: {connectors_runtime: 'agentcc-connectors:8790'}}", 1)
	if err := loadHostedFixture(t, withRuntime); err != nil {
		t.Fatalf("hosted config with connectors_runtime refused: %v", err)
	}
	both := strings.Replace(base, "mcp: {enabled: false}", "mcp: {enabled: false, egress: {connectors_runtime: 'agentcc-connectors:8790', private_allow: ['agentcc-connectors:8790']}}", 1)
	if err := loadHostedFixture(t, both); err == nil {
		t.Fatal("hosted config with an extra private_allow entry was accepted")
	}
	// Hosted MCP stays off.
	on := strings.Replace(base, "mcp: {enabled: false}", "mcp: {enabled: true, egress: {connectors_runtime: 'agentcc-connectors:8790'}}", 1)
	if err := loadHostedFixture(t, on); err == nil {
		t.Fatal("hosted MCP gate changed")
	}
}
