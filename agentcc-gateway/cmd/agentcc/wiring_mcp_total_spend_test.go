package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/contracts/schematest"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// ownToolClient is an organization's own MCP server. Its one tool is search.
type ownToolClient struct {
	tenancyClient
	calls atomic.Int32
}

func (c *ownToolClient) CallTool(context.Context, string, json.RawMessage, mcp.CallOptions) (json.RawMessage, error) {
	c.calls.Add(1)
	return json.RawMessage(`{"content":[{"type":"text","text":"found"}]}`), nil
}

// A reached monthly spend limit stops the tools on an organization's own MCP
// servers, whose calls are billed too. A used-up credit budget does not: these
// calls use no credits. Without a quota URL no pause is read.
func TestReachedSpendLimitStopsToolsOnOwnMCPServers(t *testing.T) {
	t.Setenv("AGENTCC_MCP_STATE_KEYS", mcpTestStateKey)
	pauses := map[string]string{
		"pause:org-limit:total_spend":     "2026-12",
		"pause:org-credits:managed_spend": "2026-12",
	}
	address := startTestRedis(t, map[int]map[string]string{0: pauses, 4: pauses})
	shared, err := redisstate.NewClient(redisstate.Config{Address: address, Password: quotaTestPassword, DB: 4})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = shared.Close() })

	for name, tc := range map[string]struct{ url, org, code, says string }{
		"spend limit reached":   {quotaURL(address, 0), "org-limit", "managed_spend_paused", "monthly total spend cap reached"},
		"credit budget used up": {quotaURL(address, 0), "org-credits", "", ""},
		"no pause":              {quotaURL(address, 0), "org-free", "", ""},
		"pause not read":        {"redis://:other@" + address + "/0", "org-free", "managed_billing_unavailable", "Retry shortly"},
		"no quota URL":          {"", "org-limit", "", ""},
	} {
		t.Run(name, func(t *testing.T) {
			cfg := config.DefaultConfig()
			cfg.MCP.Enabled = true
			cfg.Redis.QuotaURL = tc.url
			quota, err := newQuotaPlugin(cfg, shared)
			if err != nil {
				t.Fatal(err)
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			var mdb atomic.Pointer[modeldb.ModelDB]
			mdb.Store(modeldb.New(modeldb.BundledModels, nil))
			var org tenant.OrgConfig
			if err := json.Unmarshal([]byte(`{"mcp":{"enabled":true,"servers":{"shop":{"url":"https://shop.example"}}}}`), &org); err != nil {
				t.Fatal(err)
			}
			store := tenant.NewStore()
			store.Set(tc.org, &org)
			srv := server.New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, &mdb, store, nil)
			t.Cleanup(func() { srv.MCP().Close() })

			var billed atomic.Int32
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			d := &wiringDeps{cfg: cfg, server: srv, ctx: ctx, quota: quota, events: func(kind string, _ any) {
				if kind == mcp.EventKindMCPCall {
					billed.Add(1)
				}
			}}
			if err := initConnectors(d); err != nil {
				t.Fatal(err)
			}
			client := &ownToolClient{}
			if err := runMCPWiring(d, []mcpWiringStep{
				{"tenancy", initMCPTenancy},
				{"upstream", func(_ *wiringDeps, deps *mcp.Deps) error {
					deps.ClientFactory = func(mcp.ClientConfig) (mcp.UpstreamClient, error) { return client, nil }
					return nil
				}},
				{"billing", initMCPBilling},
			}); err != nil {
				t.Fatal(err)
			}
			if err := d.startServerWiring(); err != nil {
				t.Fatal(err)
			}

			answer, err := srv.MCP().AdminTestTool(httptest.NewRequest(http.MethodPost, "/-/mcp/test", nil), tc.org, "", "shop__search", json.RawMessage(`{}`))
			if err != nil {
				t.Fatal(err)
			}
			if answer.Code != tc.code || !strings.Contains(answer.Error, tc.says) || (tc.code == "") != (answer.Error == "") {
				t.Errorf("the call answered %+v, want code %q saying %q", answer, tc.code, tc.says)
			}
			want := int32(0)
			if tc.code == "" {
				want = 1
			}
			if calls, events := client.calls.Load(), billed.Load(); calls != want || events != want {
				t.Errorf("the tool ran %d times and %d calls were billed, want %d", calls, events, want)
			}
			if tc.code == "" {
				return
			}
			refusal := srv.MCP().Deps().SpendPause(&mcp.CallContext{Principal: mcp.Principal{OrgID: tc.org}})
			if refusal == nil {
				t.Fatal("the pause does not refuse the call")
			}
			if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Error", refusal.Object()); len(errs) > 0 {
				t.Errorf("the refusal breaks mcp-denial-v1: %v", errs)
			}
		})
	}
}
