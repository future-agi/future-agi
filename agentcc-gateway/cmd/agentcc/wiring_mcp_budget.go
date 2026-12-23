package main

import (
	"log/slog"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// Install even when Redis is absent: a configured limit then refuses, unless
// this is the only gateway, which counts for itself (toolCallCounts).
// The provider does nothing unless a virtual server has configured limits.
func initMCPBudget(d *wiringDeps, deps *mcp.Deps) error {
	if d.cfg == nil || !d.cfg.MCP.Enabled {
		return nil
	}
	if countsToolCallsItself(d) {
		slog.Info("mcp tool limits: tool calls are counted in this process (mcp.ratelimit.local); run only one gateway")
	}
	limits := mcp.NewToolLimits(toolCallCounts(d, redisstate.NewToolCallBudgetStore(d.redis)))
	deps.RateLimiter = limits
	deps.ToolBudget = limits
	return nil
}
