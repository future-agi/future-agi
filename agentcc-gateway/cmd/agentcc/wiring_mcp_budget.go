package main

import (
	"log/slog"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// Install even when Redis is absent: a configured limit then refuses, unless
// this is the only gateway, which counts for itself (toolCallCounts).
// The provider does nothing unless a virtual server has configured limits.
// The operator's fair use limits (mcp.fair_use) stand in front of it when one
// is set. Without Redis each replica counts for itself, so each applies its
// share of them (mcp.ratelimit.replicas).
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
	if fair := fairUseLimits(d.cfg.MCP, d.redis != nil); fair.Set() {
		local := ratelimitplugin.NewRateLimiter()
		var counters mcp.FairUseCounters = local
		if d.redis != nil {
			counters = redisstate.NewRateLimiter(d.redis, local, redisKeyPrefix(d.cfg)+"mcpfu:")
		}
		deps.RateLimiter = mcp.NewFairUse(fair, counters, limits)
		slog.Info("mcp fair use limits apply to every tool call",
			"org_rpm", fair.OrgRPM, "key_rpm", fair.KeyRPM, "max_concurrent", fair.MaxConcurrent, "shared", d.redis != nil)
	}
	return nil
}

func fairUseLimits(c config.MCPConfig, shared bool) mcp.FairUseLimits {
	share := func(limit int) int {
		if shared || limit <= 0 || c.RateLimit.Replicas <= 1 {
			return limit
		}
		return max(limit/c.RateLimit.Replicas, 1)
	}
	return mcp.FairUseLimits{OrgRPM: share(c.FairUse.OrgRPM), KeyRPM: share(c.FairUse.KeyRPM), MaxConcurrent: share(c.FairUse.MaxConcurrent)}
}
