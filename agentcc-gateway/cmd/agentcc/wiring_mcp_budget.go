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
// The operator's fair use limits (mcp.fair_use) apply on top, and a config
// reload replaces them. Without Redis each replica counts for itself, so each
// applies its share of them (mcp.ratelimit.replicas).
func initMCPBudget(d *wiringDeps, deps *mcp.Deps) error {
	if d.cfg == nil || !d.cfg.MCP.Enabled {
		return nil
	}
	if countsToolCallsItself(d) {
		slog.Info("mcp tool limits: tool calls are counted in this process (mcp.ratelimit.local); run only one gateway")
	}
	limits := mcp.NewToolLimits(toolCallCounts(d, redisstate.NewToolCallBudgetStore(d.redis)))
	deps.ToolBudget = limits
	local := ratelimitplugin.NewRateLimiter()
	var counters mcp.FairUseCounters = local
	if d.redis != nil {
		counters = redisstate.NewRateLimiter(d.redis, local, redisKeyPrefix(d.cfg)+"mcpfu:")
	}
	fair := mcp.NewFairUse(mcp.FairUseLimits{}, counters, limits)
	deps.RateLimiter = fair
	apply := func(c *config.Config) {
		l := fairUseLimits(c.MCP, d.redis != nil)
		fair.SetLimits(l)
		if l.Set() {
			slog.Info("mcp fair use limits apply to tool calls",
				"org_rpm", l.OrgRPM, "key_rpm", l.KeyRPM, "max_concurrent", l.MaxConcurrent, "shared", d.redis != nil)
		}
	}
	apply(d.cfg)
	d.afterServer(func() error {
		if d.server != nil {
			d.server.OnConfigReload(apply)
		}
		return nil
	})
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
