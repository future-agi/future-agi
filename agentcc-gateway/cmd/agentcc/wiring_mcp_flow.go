package main

import (
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/flow"
)

// initMCPFlow is the MCP wiring step "flow" (mcpWiringOrder). When MCP is
// enabled it installs the run-level taint-tracking flow controller backed by
// Redis when configured (with bounded in-memory fallback otherwise).
func initMCPFlow(d *wiringDeps, deps *mcp.Deps) error {
	if d.cfg == nil || !d.cfg.MCP.Enabled {
		return nil
	}
	store := flow.NewRedisTaintStore(d.redis, redisKeyPrefix(d.cfg), 0)
	deps.FlowControl = flow.NewController(store)
	return nil
}
