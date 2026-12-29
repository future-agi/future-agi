package server

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Building the server registers the credentials configured for A2A agents
// and upstream MCP servers, so every error text the gateway records leaves
// them out.
func TestServerRegistersAgentCredentials(t *testing.T) {
	a2aToken := "a2a-agent-credential-" + strings.Repeat("3", 16)
	mcpKey := "mcp-server-credential-" + strings.Repeat("4", 16)
	message := "agent said bad token " + a2aToken + "; tool server said bad key " + mcpKey
	if got := models.RedactSecrets(message); !strings.Contains(got, a2aToken) || !strings.Contains(got, mcpKey) {
		t.Fatal("the test credentials were removed before the server registered them")
	}

	cfg := config.DefaultConfig()
	// Both features stay disabled: nothing is dialled, and the credentials
	// are registered all the same.
	cfg.A2A.Agents = map[string]config.A2AAgentConfig{
		"helper": {URL: "https://agent.example.test", Auth: config.A2AAgentAuth{Type: "bearer", Token: a2aToken}},
	}
	cfg.MCP.Servers = map[string]config.MCPServerConfig{
		"tools": {URL: "https://tools.example.test", Transport: "http", Auth: config.MCPAuthConfig{Type: "api_key", Header: "X-Tool-Key", Key: mcpKey}},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil)

	got := models.RedactSecrets(message)
	if strings.Contains(got, a2aToken) {
		t.Error("the A2A agent token survived redaction")
	}
	if strings.Contains(got, mcpKey) {
		t.Error("the MCP server key survived redaction")
	}
	if !strings.Contains(got, "agent said bad token") || !strings.Contains(got, "tool server said bad key") {
		t.Errorf("the diagnosis was lost: %q", strings.NewReplacer(a2aToken, "<token>", mcpKey, "<key>").Replace(got))
	}
	if got := models.RedactForCaller(message); strings.Contains(got, a2aToken) || strings.Contains(got, mcpKey) {
		t.Error("a registered agent credential reached text meant for the caller")
	}
}
