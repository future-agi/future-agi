package main

import (
	"encoding/json"
	"strconv"
	"strings"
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
	if d := g.Check(cc); !strings.Contains(d.Message, "AGENTCC_REDIS_ADDRESS") || strings.Contains(d.Message, "Retry") {
		t.Fatalf("the refusal must name what the operator can set, and promise nothing of a retry: %q", d.Message)
	}
	open := runGuardCall(t, `{"budgets":{"enabled":false,"fail_mode":"open"},"routing":{"agents":{"envelopes":{"defaults":{"max_calls":3}}}}}`)
	if d := g.Check(open); d != nil {
		t.Fatalf("budgets.fail_mode=open must serve the call: %+v", d)
	}
	if d := g.Check(runGuardCall(t, `{}`)); d != nil {
		t.Fatalf("a run with no envelope and no run store must be served as today: %+v", d)
	}
}

// The only gateway of an install without Redis (mcp.ratelimit.local, as the
// Standalone image sets it) counts a run's calls itself: calls up to the limit
// are served, the next is refused for the limit, and another run is not.
func TestMCPRunGuardCountsLocallyOnTheOnlyGateway(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.MCP.Enabled = true
	cfg.MCP.RateLimit.Local = true
	deps := &mcp.Deps{}
	if err := initMCPRunGuard(&wiringDeps{cfg: cfg}, deps); err != nil {
		t.Fatal(err)
	}
	check := func(run, call string) *mcp.Denial {
		cc := runGuardCall(t, `{"routing":{"agents":{"envelopes":{"defaults":{"max_calls":2}}}}}`)
		cc.Agent.RunID, cc.ToolCallID = run, call
		return deps.RunGuard.Check(cc)
	}
	for _, call := range []string{"tc_1", "tc_2"} {
		if d := check("run-1", call); d != nil {
			t.Fatalf("call %s within the limit: %+v", call, d)
		}
	}
	if d := check("run-1", "tc_3"); d == nil || d.Code != mcp.CodeEnvelopeExceeded {
		t.Fatalf("call past the limit = %+v, want %s", d, mcp.CodeEnvelopeExceeded)
	}
	if d := check("run-2", "tc_4"); d != nil {
		t.Fatalf("first call of another run: %+v", d)
	}
}

// Another organization's runs, however many, do not make the only gateway forget
// that a run is paused at its limit.
func TestMCPRunGuardKeepsAPausedRunOfAnotherOrganization(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.MCP.Enabled = true
	cfg.MCP.RateLimit.Local = true
	cfg.Redis.Prefix = "gw:"
	deps := &mcp.Deps{}
	if err := initMCPRunGuard(&wiringDeps{cfg: cfg}, deps); err != nil {
		t.Fatal(err)
	}
	proto := runGuardCall(t, `{"routing":{"agents":{"envelopes":{"defaults":{"max_calls":1},"on_breach":"pause"}}}}`)
	check := func(org, run, call string) *mcp.Denial {
		cc := &mcp.CallContext{ToolCallID: call, Principal: proto.Principal, Agent: models.AgentContext{RunID: run},
			OrgConfig: proto.OrgConfig, VirtualServer: proto.VirtualServer, Upstream: proto.Upstream, Tool: proto.Tool, Args: proto.Args}
		cc.Principal.OrgID = org
		return deps.RunGuard.Check(cc)
	}
	if d := check("org-small", "run", "tc_1"); d != nil {
		t.Fatalf("first call: %+v", d)
	}
	if d := check("org-small", "run", "tc_2"); d == nil || d.Code != mcp.CodeRunPaused {
		t.Fatalf("second call = %+v, want %s", d, mcp.CodeRunPaused)
	}
	for n := range 100_001 { // one more than the gateway keeps
		if d := check("org-large", "run-"+strconv.Itoa(n), "tc_1"); d != nil {
			t.Fatalf("first call of run %d of the other organization: %+v", n, d)
		}
	}
	if d := check("org-small", "run", "tc_3"); d == nil || d.Code != mcp.CodeRunPaused {
		t.Fatalf("the paused run's next call = %+v, want %s", d, mcp.CodeRunPaused)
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
