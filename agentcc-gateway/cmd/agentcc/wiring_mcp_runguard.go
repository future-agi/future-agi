package main

import (
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// initMCPRunGuard is the MCP wiring step "runguard" (mcpWiringOrder). When MCP
// is enabled it installs the envelope run guard (mcp.EnvelopeRunGuard), which
// reserveBudget checks before every tool call's budget holds. It reads the
// state model calls read, over the clients they use, and opens no new
// network surface:
//   - run stops from the run budget's scopes, the agentbudget plugin's
//     store on this gateway's Redis (none without Redis: no stop recorded);
//   - the run's envelope tool-call count on the shared tool-call store the
//     MCP tool budgets use, under redis.prefix (without Redis refusing,
//     unless this is the only gateway: toolCallCounts).
//
// A run state that cannot be read fails as a model call's does: closed
// unless the org sets budgets.fail_mode=open.
func initMCPRunGuard(d *wiringDeps, deps *mcp.Deps) error {
	if d.cfg == nil || !d.cfg.MCP.Enabled {
		return nil
	}
	deps.RunGuard = mcp.NewRunGuard(mcp.RunGuardConfig{
		States:    runBudgetStates(d),
		Calls:     toolCallCounts(d, redisstate.NewToolCallBudgetStore(d.redis)),
		KeyPrefix: redisKeyPrefix(d.cfg),
	})
	return nil
}

// runBudgetStates is the run-budget plugin's scopes (wiring step
// agentbudget, before mcp), or nil when it has no store.
func runBudgetStates(d *wiringDeps) mcp.RunStates {
	for _, p := range d.plugins {
		if ab, ok := p.(*agentbudget.Plugin); ok {
			if scopes := ab.Scopes(); scopes != nil {
				return scopes
			}
		}
	}
	return nil
}
