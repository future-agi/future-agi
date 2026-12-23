package main

import (
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"testing"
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
