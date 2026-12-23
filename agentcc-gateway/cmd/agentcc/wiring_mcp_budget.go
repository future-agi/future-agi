package main

import (
	"log/slog"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// Install even when Redis is absent: explicitly configured limits must
// refuse rather than falling back to independent replica-local counters.
// The provider does nothing unless a virtual server has configured limits.
// The operator's fair use limits (mcp.fair_use) stand in front of it when one
// is set. They keep working without Redis, each replica counting for itself.
func initMCPBudget(d *wiringDeps, deps *mcp.Deps) error {
	if d.cfg == nil || !d.cfg.MCP.Enabled {
		return nil
	}
	limits := mcp.NewToolLimits(redisstate.NewToolCallBudgetStore(d.redis))
	deps.RateLimiter = limits
	deps.ToolBudget = limits
	if fair := fairUseLimits(d.cfg.MCP.FairUse); fair.Set() {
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

func fairUseLimits(c config.MCPFairUseConfig) mcp.FairUseLimits {
	return mcp.FairUseLimits{OrgRPM: c.OrgRPM, KeyRPM: c.KeyRPM, MaxConcurrent: c.MaxConcurrent}
}
