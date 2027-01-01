package main

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/contracts/schematest"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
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
	month := time.Now().UTC().Format("2006-01") // a pause heard before holds in its own month
	pauses := map[string]string{
		"pause:org-limit:total_spend":     month,
		"pause:org-credits:managed_spend": month,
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
			if tc.code != "" {
				// A call waits only spendPauseWait for the answer, and the first question also
				// opens the connection. Once the pause is heard, it holds for a slow answer too.
				waitFor(t, "the pause to be heard", 5*spendPauseLimit, func() bool {
					return srv.MCP().Deps().SpendPause(&mcp.CallContext{Principal: mcp.Principal{OrgID: tc.org}}) != nil
				})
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
	var days atomic.Int64 // read by questions that go on beside the calls
	store := &pauseStore{paused: map[string]bool{"org-limit": true, "org-raised": true}}
	client := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1", MaxRetries: -1})
	client.AddHook(store)
	t.Cleanup(func() { _ = client.Close() })
	pause := mcpSpendPause(client, func() time.Time { return december.AddDate(0, 0, int(days.Load())) })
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

	days.Store(3)
	expect("away in the next month", "org-limit", "")
}

// pauseStore is a Redis that holds the total spend pauses, until it is away.
type pauseStore struct {
	paused map[string]bool
	away   bool
}

func (s *pauseStore) DialHook(next redis.DialHook) redis.DialHook { return next }

func (s *pauseStore) ProcessHook(next redis.ProcessHook) redis.ProcessHook { return next }

func (s *pauseStore) ProcessPipelineHook(redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(_ context.Context, cmds []redis.Cmder) (err error) {
		for _, cmd := range cmds {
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
			err = cmp.Or(err, cmd.Err())
		}
		return err
	}
}

// slowPauseRedis is a real connection to a Redis that is quick for the checks of requests
// and holds every question for a tool call until release is called. asked is how many
// connections such a question came on, and held is how many are currently blocked.
func slowPauseRedis(t *testing.T) (address string, asked, held *atomic.Int32, release func()) {
	t.Helper()
	backend := startTestRedis(t, nil)
	asked, held = new(atomic.Int32), new(atomic.Int32)
	gate := make(chan struct{})
	release = sync.OnceFunc(func() { close(gate) })
	t.Cleanup(release)
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = listener.Close() })
	forward := func(client net.Conn) {
		defer client.Close()
		server, err := net.Dial("tcp", backend)
		if err != nil {
			return
		}
		defer server.Close()
		go func() { _, _ = io.Copy(client, server) }()
		counted, buf := false, make([]byte, 64<<10)
		for {
			n, err := client.Read(buf)
			if err != nil {
				return
			}
			if sent := string(buf[:n]); strings.Contains(sent, ":total_spend") && !strings.Contains(sent, "quota:") {
				if !counted {
					counted = true
					asked.Add(1)
				}
				held.Add(1)
				<-gate
				held.Add(-1)
			}
			if _, err := server.Write(buf[:n]); err != nil {
				return
			}
		}
	}
	go func() {
		for {
			client, err := listener.Accept()
			if err != nil {
				return
			}
			go forward(client)
		}
	}()
	return listener.Addr().String(), asked, held, release
}

// The questions for calls to own tools do not use the connections of the check that each
// model call waits for: while they are slow, no model call is refused or held up.
func TestCallsToOwnToolsLeaveTheChecksOfModelCallsTheirConnections(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.MCP.Enabled = true
	address, asked, held, release := slowPauseRedis(t)
	cfg.Redis.QuotaURL = quotaURL(address, 0)
	quota, err := newQuotaPlugin(cfg, nil)
	if err != nil {
		t.Fatal(err)
	}
	var deps mcp.Deps
	if err := initMCPBilling(&wiringDeps{cfg: cfg, quota: quota}, &deps); err != nil {
		t.Fatal(err)
	}
	var tools sync.WaitGroup
	defer tools.Wait()
	defer release()
	call := func(i int) {
		tools.Go(func() {
			if refusal := deps.SpendPause(&mcp.CallContext{Principal: mcp.Principal{OrgID: fmt.Sprint("org-", i)}}); refusal != nil {
				t.Errorf("a call to an own tool is refused: %+v", refusal)
			}
		})
	}
	// One question can take the whole line. The other calls come while the first question
	// is held, so that they need a second one.
	call(0)
	waitFor(t, "the first question", 5*time.Second, func() bool { return held.Load() >= 1 })
	for i := range 40*runtime.GOMAXPROCS(0) - 1 { // go-redis opens 10 connections for each CPU
		call(i + 1)
	}
	waitFor(t, "the second question", 5*time.Second, func() bool { return held.Load() >= spendPauseAsks })
	// Model checks must succeed while every spend-pause connection stays blocked on the gate.
	for i := range 5 {
		result := quota.ProcessRequest(t.Context(), &models.RequestContext{Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-1"}})
		if result.Error != nil {
			t.Errorf("model call %d: %v", i, result.Error)
		}
	}
	if n := held.Load(); n != spendPauseAsks {
		t.Errorf("held questions = %d, want %d", n, spendPauseAsks)
	}
	if n := asked.Load(); n != spendPauseAsks {
		t.Errorf("the questions came on %d connections, want %d", n, spendPauseAsks)
	}
	release()
}

func TestMCPSpendPauseRefusesUnpaidInvoiceWithPaymentMessage(t *testing.T) {
	now := time.Date(2027, 1, 5, 12, 0, 0, 0, time.UTC)
	client := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1", MaxRetries: -1})
	client.AddHook(&paymentPauseHook{keys: map[string]string{"pause:org-unpaid:payment": "2026-12"}})
	t.Cleanup(func() { _ = client.Close() })

	pause := mcpSpendPause(client, func() time.Time { return now })
	refusal := pause(&mcp.CallContext{Principal: mcp.Principal{OrgID: "org-unpaid"}})
	if refusal == nil {
		t.Fatal("expected unpaid org to be refused")
	}
	if refusal.HTTPStatus != http.StatusPaymentRequired {
		t.Fatalf("HTTPStatus = %d, want 402", refusal.HTTPStatus)
	}
	if refusal.Message != quotaplugin.PaymentPausedMessage {
		t.Fatalf("Message = %q, want %q", refusal.Message, quotaplugin.PaymentPausedMessage)
	}
	if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Error", refusal.Object()); len(errs) > 0 {
		t.Fatalf("payment refusal breaks mcp-denial-v1: %v", errs)
	}
}

type paymentPauseHook struct {
	keys map[string]string
}

func (h *paymentPauseHook) DialHook(next redis.DialHook) redis.DialHook { return next }
func (h *paymentPauseHook) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error { return next(ctx, cmd) }
}
func (h *paymentPauseHook) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		for _, cmd := range cmds {
			sc, ok := cmd.(*redis.StringCmd)
			if !ok || len(cmd.Args()) < 2 {
				continue
			}
			key, _ := cmd.Args()[1].(string)
			if val, exists := h.keys[key]; exists {
				sc.SetVal(val)
			} else {
				sc.SetErr(redis.Nil)
			}
		}
		return nil
	}
}

// On the first of a month the tools and the connector proxy, which both ask this check,
// are open again although last month's limit is still written. An unpaid invoice holds,
// whatever its key says.
func TestMCPSpendPauseEndsWithItsMonthButNotForAnUnpaidInvoice(t *testing.T) {
	pauses := map[string]string{
		"pause:org-limit:total_spend":     "2026-12",
		"pause:org-unpaid:payment":        "2026-12",
		"pause:org-both:payment":          "unpaid",
		"pause:org-both:total_spend":      "2026-12",
		"pause:org-credits:managed_spend": "2026-12",
	}
	client := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1", MaxRetries: -1})
	client.AddHook(&paymentPauseHook{keys: pauses})
	t.Cleanup(func() { _ = client.Close() })
	now := time.Date(2026, 12, 31, 23, 59, 59, 0, time.UTC)
	check := mcpSpendPause(client, func() time.Time { return now })
	ask := func(org string) *mcp.Denial {
		return check(&mcp.CallContext{Principal: mcp.Principal{OrgID: org}})
	}
	if d := ask("org-limit"); d == nil || d.HTTPStatus != http.StatusPaymentRequired || d.Message != quotaplugin.TotalSpendPausedMessage {
		t.Errorf("in December the spend limit answers %+v", d)
	}

	now = now.Add(time.Second)
	for _, org := range []string{"org-limit", "org-credits"} {
		if d := ask(org); d != nil {
			t.Errorf("in January %s is still refused: %+v", org, d)
		}
	}
	for _, org := range []string{"org-unpaid", "org-both"} {
		if d := ask(org); d == nil || d.HTTPStatus != http.StatusPaymentRequired || d.Message != quotaplugin.PaymentPausedMessage {
			t.Errorf("in January %s answers %+v, want the unpaid invoice's refusal", org, d)
		}
	}
}
