package main

import "github.com/futureagi/agentcc-gateway/internal/redisstate"

// toolCallCounts is what the tool-call limits of runs and virtual servers are
// counted on: shared, over Redis, or the memory of a gateway without Redis that is
// configured as the only one (mcp.ratelimit.local). Without either every
// operation fails, so a configured limit refuses.
func toolCallCounts(d *wiringDeps, shared *redisstate.ToolCallBudgetStore) redisstate.ToolCallCounts {
	if countsToolCallsItself(d) {
		return redisstate.NewMemoryToolCallCounts()
	}
	return shared
}

// countsToolCallsItself is false for one of several gateways, whose Redis is
// configured but could not be used.
func countsToolCallsItself(d *wiringDeps) bool {
	return d.redis == nil && d.cfg.MCP.RateLimit.Local && d.cfg.MCP.RateLimit.Replicas <= 1
}
