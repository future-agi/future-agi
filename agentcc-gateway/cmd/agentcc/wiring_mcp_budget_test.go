package main

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

func TestW5bLimitsProviderWired(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.MCP.Enabled = true
	cfg.MCP.StateKeys = []string{mcpTestStateKey}
	srv := newWiringServer(t, true)
	d := &wiringDeps{cfg: cfg, server: srv}
	if err := initMCP(d); err != nil {
		t.Fatal(err)
	}
	if err := d.startServerWiring(); err != nil {
		t.Fatal(err)
	}
	if _, ok := srv.MCP().Deps().RateLimiter.(*mcp.ToolLimits); !ok {
		t.Fatal("rate provider not installed")
	}
	if _, ok := srv.MCP().Deps().ToolBudget.(*mcp.ToolLimits); !ok {
		t.Fatal("count provider not installed")
	}
	cfg.MCP.Enabled = false
	deps := &mcp.Deps{}
	if err := initMCPBudget(d, deps); err != nil || deps.RateLimiter != nil || deps.ToolBudget != nil {
		t.Fatal("disabled MCP installed provider")
	}
}

// A gateway whose config sets a fair use limit applies it: the second call in
// the minute is refused. One that sets none installs no such limiter.
func TestFairUseLimitsWired(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.MCP.Enabled = true
	cfg.MCP.FairUse.KeyRPM = 1
	deps := &mcp.Deps{}
	if err := initMCPBudget(&wiringDeps{cfg: cfg}, deps); err != nil {
		t.Fatal(err)
	}
	call := func() *mcp.Denial {
		_, d := deps.RateLimiter.Admit(&mcp.CallContext{Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org", KeyID: "key"}})
		return d
	}
	if d := call(); d != nil {
		t.Fatalf("first call: %v", d)
	}
	if d := call(); d == nil || d.Code != "tool_rate_limited" {
		t.Fatalf("second call in the minute: %v, want tool_rate_limited", d)
	}
	if _, ok := deps.ToolBudget.(*mcp.ToolLimits); !ok {
		t.Fatal("fair use replaced the run's tool call budget")
	}
}

// Without Redis each of several gateways counts for itself, so each applies its
// share of a limit and never less than one call; with Redis they share it.
func TestFairUseLimitsSharedByReplicas(t *testing.T) {
	c := config.DefaultConfig().MCP
	c.FairUse = config.MCPFairUseConfig{OrgRPM: 600, KeyRPM: 2}
	c.RateLimit.Replicas = 3
	if got, want := fairUseLimits(c, false), (mcp.FairUseLimits{OrgRPM: 200, KeyRPM: 1}); got != want {
		t.Errorf("without Redis: %+v, want %+v", got, want)
	}
	if got, want := fairUseLimits(c, true), (mcp.FairUseLimits{OrgRPM: 600, KeyRPM: 2}); got != want {
		t.Errorf("with Redis: %+v, want %+v", got, want)
	}
}

// Without Redis a virtual server's limits are counted by the only gateway of an
// install (mcp.ratelimit.local). Any other refuses, and names what to set.
func TestVirtualServerLimitsWithoutRedis(t *testing.T) {
	const limits = `{"mcp":{"virtual_servers":{"vs":{"id":"vs-1","budgets":{"rpm_per_key":1,"max_tool_calls_per_run":1}}}}}`
	wired := func(local bool) *mcp.Deps {
		cfg := config.DefaultConfig()
		cfg.MCP.Enabled = true
		cfg.MCP.RateLimit.Local = local
		deps := &mcp.Deps{}
		if err := initMCPBudget(&wiringDeps{cfg: cfg}, deps); err != nil {
			t.Fatal(err)
		}
		return deps
	}
	// minute and run are the refusals of one call by the limit a minute and by
	// the limit of the run.
	call := func(deps *mcp.Deps, id string) (minute, run *mcp.Denial) {
		cc := runGuardCall(t, limits)
		cc.ToolCallID = id
		_, minute = deps.RateLimiter.Admit(cc)
		_, run = deps.ToolBudget.Hold(cc, 0)
		return minute, run
	}

	only := wired(true)
	if minute, run := call(only, "tc_1"); minute != nil || run != nil {
		t.Fatalf("first call: %+v, %+v", minute, run)
	}
	minute, run := call(only, "tc_2")
	if minute == nil || minute.Code != "tool_rate_limited" {
		t.Errorf("second call in the minute = %+v, want tool_rate_limited", minute)
	}
	if run == nil || run.Code != "tool_budget_exhausted" {
		t.Errorf("second call of the run = %+v, want tool_budget_exhausted", run)
	}

	minute, run = call(wired(false), "tc_1")
	for name, d := range map[string]*mcp.Denial{"minute": minute, "run": run} {
		if d == nil || d.Code != mcp.CodePolicyUnavailable || !strings.Contains(d.Message, "AGENTCC_MCP_LOCAL_LIMITS=true") {
			t.Errorf("%s limit on a gateway that may be one of several = %+v, want a refusal that names the setting", name, d)
		}
	}
}
