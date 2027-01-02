package main

import (
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/policy"
)

// initMCPPolicy is the MCP wiring step "policy" (mcpWiringOrder). When MCP is
// enabled it installs the MCP Policy v2 evaluator backed by Redis when
// configured (falling back to bounded in-memory run history otherwise).
func initMCPPolicy(d *wiringDeps, deps *mcp.Deps) error {
	if d.cfg == nil || !d.cfg.MCP.Enabled {
		return nil
	}
	history := policy.NewRedisRunHistoryStore(d.redis, redisKeyPrefix(d.cfg), 0)
	deps.ToolPolicy = policy.NewEvaluator(history)
	return nil
}
