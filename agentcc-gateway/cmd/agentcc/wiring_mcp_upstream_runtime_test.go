package main

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// TestConnectorsRuntimeWiresWithTheGuardAndTheCatalog: with
// mcp.egress.connectors_runtime set, the whole MCP wiring and its server
// callbacks complete. The upstream step's callback runs before the step that
// hands the shared deps to the server, so it must read the guard and the
// catalog admission from those shared deps, not from the server.
func TestConnectorsRuntimeWiresWithTheGuardAndTheCatalog(t *testing.T) {
	t.Setenv("AGENTCC_MCP_STATE_KEYS", mcpTestStateKey)
	if _, err := k2Wired(t, func(c *config.Config) {
		c.MCP.Egress.ConnectorsRuntime = "agentcc-connectors:8790"
	}); err != nil {
		t.Fatalf("MCP wiring with mcp.egress.connectors_runtime set: %v", err)
	}
}

// TestConnectorsRuntimeStillNeedsTheGuard: a runtime address that is not a
// host:port is still refused at wiring, so the change does not loosen the
// check, only reads it from the right place.
func TestConnectorsRuntimeStillNeedsTheGuard(t *testing.T) {
	t.Setenv("AGENTCC_MCP_STATE_KEYS", mcpTestStateKey)
	if _, err := k2Wired(t, func(c *config.Config) {
		c.MCP.Egress.ConnectorsRuntime = "not-a-host-port"
	}); err == nil {
		t.Fatal("a malformed mcp.egress.connectors_runtime wired without an error")
	}
}
