package main

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func runGuardWiring(t *testing.T, plugins ...any) (*wiringDeps, mcp.RunGuard) {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.MCP.Enabled = true
	cfg.MCP.StateKeys = []string{mcpTestStateKey}
	srv := newWiringServer(t, true)
	d := &wiringDeps{cfg: cfg, server: srv}
	for _, p := range plugins {
		if ab, ok := p.(*agentbudget.Plugin); ok {
			d.plugins = append(d.plugins, ab)
		}
	}
	if err := initMCP(d); err != nil {
		t.Fatal(err)
	}
	if err := d.startServerWiring(); err != nil {
		t.Fatal(err)
	}
	return d, srv.MCP().Deps().RunGuard
}

func runGuardCall(t *testing.T, org string) *mcp.CallContext {
	t.Helper()
	var cfg tenant.OrgConfig
	if err := json.Unmarshal([]byte(org), &cfg); err != nil {
		t.Fatal(err)
	}
	return &mcp.CallContext{
		ToolCallID:    "tc_wiring",
		Principal:     mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-1", KeyID: "key-1"},
		Agent:         models.AgentContext{RunID: "run-1"},
		OrgConfig:     &cfg,
		VirtualServer: "vs-1",
		Upstream:      mcp.UpstreamRef{ServerID: "mock"},
		Tool:          mcp.ToolRef{ExposedName: "mock__echo", UpstreamName: "echo"},
		Args:          json.RawMessage(`{}`),
	}
}

// initMCPRunGuard installs the envelope run guard, not the no-op default,
// whenever MCP is enabled; with MCP off it installs nothing.
func TestMCPRunGuardIsInstalledWhenMCPIsEnabled(t *testing.T) {
	d, g := runGuardWiring(t)
	if _, ok := g.(*mcp.EnvelopeRunGuard); !ok {
		t.Fatalf("Deps.RunGuard = %T, want *mcp.EnvelopeRunGuard", g)
	}
	d.cfg.MCP.Enabled = false
	deps := &mcp.Deps{}
	if err := initMCPRunGuard(d, deps); err != nil || deps.RunGuard != nil {
		t.Fatalf("disabled MCP installed a run guard: %T, %v", deps.RunGuard, err)
	}
}

// With no Redis, an envelope's call cap cannot be counted: the call fails
// closed (policy_unavailable), as a model call's run state does, unless the
// org sets budgets.fail_mode=open. A run with no envelope is served as today.
func TestMCPRunGuardWithoutRedisFailsAnEnvelopeClosed(t *testing.T) {
	_, g := runGuardWiring(t)
	cc := runGuardCall(t, `{"routing":{"agents":{"envelopes":{"defaults":{"max_calls":3}}}}}`)
	if d := g.Check(cc); d == nil || d.Code != mcp.CodePolicyUnavailable {
		t.Fatalf("envelope cap with no Redis: denial = %+v, want %s", d, mcp.CodePolicyUnavailable)
	}
	open := runGuardCall(t, `{"budgets":{"enabled":false,"fail_mode":"open"},"routing":{"agents":{"envelopes":{"defaults":{"max_calls":3}}}}}`)
	if d := g.Check(open); d != nil {
		t.Fatalf("budgets.fail_mode=open must serve the call: %+v", d)
	}
	if d := g.Check(runGuardCall(t, `{}`)); d != nil {
		t.Fatalf("a run with no envelope and no run store must be served as today: %+v", d)
	}
}

// The guard reads run stops from the model path's run-budget scopes (the
// agentbudget plugin's store): when that store cannot be read, a call in a
// run fails closed as a chat call in that run would.
func TestMCPRunGuardReadsTheModelPathRunStore(t *testing.T) {
	plugin := agentbudget.New(agentbudget.Deps{Store: redisstate.NewAgentBudgetStore(nil, "test:")})
	_, g := runGuardWiring(t, plugin)
	if d := g.Check(runGuardCall(t, `{}`)); d == nil || d.Code != mcp.CodePolicyUnavailable {
		t.Fatalf("unreadable run store: denial = %+v, want %s", d, mcp.CodePolicyUnavailable)
	}
	if d := g.Check(runGuardCall(t, `{"budgets":{"enabled":false,"fail_mode":"open"}}`)); d != nil {
		t.Fatalf("budgets.fail_mode=open must serve the call: %+v", d)
	}
}
