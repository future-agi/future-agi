package main

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/oklog/ulid/v2"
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
	if _, ok := srv.MCP().Deps().RateLimiter.(*mcp.FairUse); !ok {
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
// the minute is refused.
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

// On the limiter the gateway runs with, a call refused for too many at once gives
// back its minute, in the gateway's memory and (with TEST_REDIS_ADDR) in Redis.
func TestFairUseRefusalGivesTheMinuteBack(t *testing.T) {
	for _, store := range []string{"memory", "redis"} {
		t.Run(store, func(t *testing.T) {
			cfg := config.DefaultConfig()
			cfg.MCP.Enabled = true
			cfg.MCP.FairUse = config.MCPFairUseConfig{OrgRPM: 3, MaxConcurrent: 1}
			d := &wiringDeps{cfg: cfg}
			if store == "redis" {
				addr := os.Getenv("TEST_REDIS_ADDR")
				if addr == "" {
					t.Skip("TEST_REDIS_ADDR is not set")
				}
				client, err := redisstate.NewClient(redisstate.Config{Address: addr, DB: 13})
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() { client.Close() })
				d.redis = client
			}
			deps := &mcp.Deps{}
			if err := initMCPBudget(d, deps); err != nil {
				t.Fatal(err)
			}
			org := "fair-" + ulid.Make().String()
			// As a tools/call does: the minute, then the place. The end of a call
			// that was admitted is the end of one that reached its tool.
			admit := func(key string) (func(), *mcp.Denial) {
				cc := &mcp.CallContext{Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: org, KeyID: key}}
				release, d := deps.RateLimiter.Admit(cc)
				if d != nil {
					return nil, d
				}
				leave, d := deps.RateLimiter.(*mcp.FairUse).Enter(cc)
				if d != nil {
					release()
					return nil, d
				}
				return func() { cc.Dispatched = true; leave(); release() }, nil
			}
			if store == "redis" {
				// Redis counts by the calendar minute: keep all calls inside one.
				if s := time.Now().Unix() % 60; s >= 55 {
					time.Sleep(time.Duration(61-s) * time.Second)
				}
			}
			release, d1 := admit("a")
			if d1 != nil {
				t.Fatal(d1)
			}
			for range 5 {
				if _, d := admit("b"); d == nil || !strings.Contains(d.Message, "at once") {
					t.Fatalf("call while another runs: %+v", d)
				}
			}
			release()
			// Two of three calls a minute are left, whatever was refused.
			for n := range 2 {
				release, d := admit("b")
				if d != nil {
					t.Fatalf("call %d: %+v", n, d)
				}
				release()
			}
			if _, d := admit("b"); d == nil || !strings.Contains(d.Message, "at most 3 a minute") {
				t.Fatalf("fourth call of the minute: %+v", d)
			}
		})
	}
}

// A config reload applies the limits it holds, also when none was set before.
func TestFairUseLimitsFollowAReload(t *testing.T) {
	admin := strings.Repeat("local-test-", 4)
	path := filepath.Join(t.TempDir(), "config.yaml")
	write := func(rpm int) {
		t.Helper()
		if err := os.WriteFile(path, fmt.Appendf(nil, "admin: {token: %s}\nmcp: {fair_use: {key_rpm: %d}}\n", admin, rpm), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	write(0)
	cfg := config.DefaultConfig()
	cfg.MCP.Enabled = true
	cfg.Admin.Token = admin
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	// As at startup: the limits are wired before there is a server.
	d := &wiringDeps{cfg: cfg}
	deps := &mcp.Deps{}
	if err := initMCPBudget(d, deps); err != nil {
		t.Fatal(err)
	}
	srv := server.New(cfg, path, registry, pipeline.NewEngine(), nil, nil, nil, nil, nil, nil, nil)
	d.server = srv
	if err := d.startServerWiring(); err != nil {
		t.Fatal(err)
	}
	served := func() (n int) {
		for range 5 {
			cc := &mcp.CallContext{Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org", KeyID: "key"}}
			if release, d := deps.RateLimiter.Admit(cc); d == nil {
				cc.Dispatched = true
				release()
				n++
			}
		}
		return n
	}
	if n := served(); n != 5 {
		t.Fatalf("%d of 5 calls served with no limit", n)
	}
	write(2)
	req := httptest.NewRequest(http.MethodPost, "/-/reload", nil)
	req.Header.Set("Authorization", "Bearer "+admin)
	w := httptest.NewRecorder()
	srv.AdminHandler().ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("reload: %d %s", w.Code, w.Body)
	}
	if n := served(); n != 2 {
		t.Fatalf("%d of 5 calls served after a reload to key_rpm 2", n)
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
