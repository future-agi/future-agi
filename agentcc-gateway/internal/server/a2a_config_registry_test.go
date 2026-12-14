package server

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// The A2A agents in the operator's config file keep a plain client: no egress
// guard, so an in-cluster http:// or private address is reached even when
// mcp.egress.private_allow does not list it.
func TestConfigA2AAgentsKeepAPlainClient(t *testing.T) {
	cfg := config.A2AConfig{
		Enabled: true,
		Agents: map[string]config.A2AAgentConfig{
			"in-cluster": {URL: "http://agent.default.svc.cluster.local:8080"},
			"lan":        {URL: "http://10.0.0.12:9000"},
		},
	}

	reg := configA2ARegistry(cfg)

	if reg.Egress() != nil {
		t.Fatal("config-file A2A agents dial through the egress guard")
	}
	for name, agentCfg := range cfg.Agents {
		agent, ok := reg.Get(name)
		if !ok {
			t.Fatalf("agent %q missing from the registry", name)
		}
		if agent.URL != agentCfg.URL {
			t.Fatalf("agent %q URL = %q, want %q", name, agent.URL, agentCfg.URL)
		}
	}
}
