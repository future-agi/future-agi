package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/contracts/schematest"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	quotaplugin "github.com/futureagi/agentcc-gateway/internal/plugins/quota"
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
		"pause not read":        {"redis://:other@" + address + "/0", "org-free", "", ""},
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

// While the quota Redis does not answer, an organization goes on using its own
// tools unless this gateway knows that its limit was reached this month.
func TestOwnToolsWhileThePauseCannotBeRead(t *testing.T) {
	december := time.Date(2026, 12, 30, 12, 0, 0, 0, time.UTC)
	now := december
	store := &pauseStore{paused: map[string]bool{"org-limit": true, "org-raised": true}}
	client := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1", MaxRetries: -1})
	client.AddHook(store)
	t.Cleanup(func() { _ = client.Close() })
	pause := mcpSpendPause(quotaplugin.New(client, true), func() time.Time { return now })
	expect := func(when, org, code string) {
		t.Helper()
		got := ""
		if refusal := pause(&mcp.CallContext{Principal: mcp.Principal{OrgID: org}}); refusal != nil {
			got = refusal.Code
			if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Error", refusal.Object()); len(errs) > 0 {
				t.Errorf("%s: the refusal breaks mcp-denial-v1: %v", when, errs)
			}
		}
		if got != code {
			t.Errorf("%s: %s is answered %q, want %q", when, org, got, code)
		}
	}

	expect("before", "org-limit", "managed_spend_paused")
	expect("before", "org-raised", "managed_spend_paused")
	expect("before", "org-free", "")
	store.paused["org-raised"] = false
	expect("limit raised", "org-raised", "")

	store.away = true
	expect("away", "org-limit", "managed_billing_unavailable")
	expect("away", "org-raised", "")
	expect("away", "org-free", "")
	expect("away", "org-never-seen", "")

	now = december.AddDate(0, 0, 3)
	expect("away in the next month", "org-limit", "")
}

// pauseStore is a Redis that holds the total spend pauses, until it is away.
type pauseStore struct {
	paused map[string]bool
	away   bool
}

func (s *pauseStore) DialHook(next redis.DialHook) redis.DialHook { return next }

func (s *pauseStore) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}

func (s *pauseStore) ProcessHook(redis.ProcessHook) redis.ProcessHook {
	return func(_ context.Context, cmd redis.Cmder) error {
		key, _ := cmd.Args()[1].(string)
		org := strings.TrimSuffix(strings.TrimPrefix(key, "pause:"), ":total_spend")
		switch get, isGet := cmd.(*redis.StringCmd); {
		case s.away || !isGet:
			cmd.SetErr(errors.New("no answer"))
		case s.paused[org]:
			get.SetVal("2026-12")
		default:
			cmd.SetErr(redis.Nil)
		}
		return cmd.Err()
	}
}
