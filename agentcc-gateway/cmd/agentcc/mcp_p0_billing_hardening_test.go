package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"gopkg.in/yaml.v3"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/config"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/server"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func p0TestRedis(t *testing.T) (*redisstate.Client, string) {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		addr = "127.0.0.1:6379"
	}
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, Timeout: 2 * time.Second})
	if err != nil {
		t.Skipf("skipping: Redis unavailable at %s: %v", addr, err)
	}
	prefix := fmt.Sprintf("test:p0mcp:%s:%d:", strings.ReplaceAll(t.Name(), "/", "_"), time.Now().UnixNano())
	rdb := client.Redis()
	t.Cleanup(func() {
		ctx := context.Background()
		iter := rdb.Scan(ctx, 0, prefix+"*", 1000).Iterator()
		var keys []string
		for iter.Next(ctx) {
			keys = append(keys, iter.Val())
		}
		if len(keys) > 0 {
			rdb.Del(ctx, keys...)
		}
		client.Close()
	})
	return client, prefix
}

type p0FlakyLedger struct {
	billing.Ledger
	failSettle atomic.Bool
	failVoid   atomic.Bool
}

func (l *p0FlakyLedger) Settle(ctx context.Context, org, holdID string, rec billing.Settlement) (billing.SettleResult, error) {
	if l.failSettle.Load() {
		return billing.SettleResult{}, errors.New("simulated ledger settle outage")
	}
	return l.Ledger.Settle(ctx, org, holdID, rec)
}

func (l *p0FlakyLedger) Void(ctx context.Context, org, holdID string, rec billing.Settlement) (billing.SettleResult, error) {
	if l.failVoid.Load() {
		return billing.SettleResult{}, errors.New("simulated ledger void outage")
	}
	return l.Ledger.Void(ctx, org, holdID, rec)
}

type p0DenyRunGuard struct{}

func (p0DenyRunGuard) Check(*mcp.CallContext) *mcp.Denial {
	return &mcp.Denial{
		Type:       models.ErrTypePermission,
		Code:       "run_guard_blocked",
		Message:    "blocked after credit hold to test pre-dispatch void",
		HTTPStatus: http.StatusForbidden,
	}
}

func p0MockMCPUpstream(t *testing.T, onCall func()) (*httptest.Server, *atomic.Int32) {
	t.Helper()
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/mcp" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		if r.Method == http.MethodDelete {
			w.WriteHeader(http.StatusOK)
			return
		}
		var msg struct {
			JSONRPC string          `json:"jsonrpc"`
			ID      json.RawMessage `json:"id"`
			Method  string          `json:"method"`
		}
		if err := json.NewDecoder(r.Body).Decode(&msg); err != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		if msg.Method == "notifications/initialized" {
			w.WriteHeader(http.StatusAccepted)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		switch msg.Method {
		case "initialize":
			w.Header().Set("Mcp-Session-Id", "up-session-1")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"jsonrpc": "2.0",
				"id":      msg.ID,
				"result": map[string]any{
					"protocolVersion": "2025-11-25",
					"capabilities":    map[string]any{"tools": map[string]any{}},
					"serverInfo":      map[string]any{"name": "mock-exa", "version": "1.0.0"},
				},
			})
		case "tools/list":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"jsonrpc": "2.0",
				"id":      msg.ID,
				"result": map[string]any{
					"tools": []map[string]any{
						{"name": "search", "description": "Search", "inputSchema": map[string]any{"type": "object"}},
					},
				},
			})
		case "tools/call":
			calls.Add(1)
			if onCall != nil {
				onCall()
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"jsonrpc": "2.0",
				"id":      msg.ID,
				"result": map[string]any{
					"content": []map[string]any{{"type": "text", "text": "search-ok"}},
				},
			})
		default:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"jsonrpc": "2.0",
				"id":      msg.ID,
				"error":   map[string]any{"code": -32601, "message": "method not found"},
			})
		}
	}))
	t.Cleanup(srv.Close)
	return srv, &calls
}

type p0GatewayInstance struct {
	srv     *server.Server
	deps    *wiringDeps
	metrics *metrics.Registry
	holder  *mcpOrgCreditsHolder
	cancel  context.CancelFunc
}

func p0BuildWiredGateway(
	t *testing.T,
	redisClient *redisstate.Client,
	prefix string,
	keyStore *auth.KeyStore,
	orgLedger *creditsplugin.OrgLedger,
	orgID string,
	upstreamURL string,
	runGuard mcp.RunGuard,
) *p0GatewayInstance {
	t.Helper()
	t.Setenv("AGENTCC_MCP_STATE_KEYS", mcpTestStateKey)

	cfg := config.DefaultConfig()
	cfg.MCP.Enabled = true
	cfg.MCP.StateKeys = []string{mcpTestStateKey}
	cfg.Auth.Enabled = true
	cfg.Prometheus.Enabled = true
	cfg.Redis.Enabled = true
	cfg.Redis.Prefix = prefix
	cfg.Managed.RequireRedis = false

	if upstreamURL != "" {
		u, err := url.Parse(upstreamURL)
		if err != nil {
			t.Fatalf("url.Parse(%q): %v", upstreamURL, err)
		}
		cfg.MCP.Egress.PrivateAllow = []string{u.Host}
		cfg.MCP.ManagedServers = map[string]config.ManagedMCPServerConfig{
			"exa": {
				URL:       upstreamURL + "/mcp",
				Transport: "http",
			},
		}
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	var mdb atomic.Pointer[modeldb.ModelDB]
	mdb.Store(modeldb.New(modeldb.BundledModels, nil))

	tenantStore := tenant.NewStore()
	if upstreamURL != "" {
		orgDefault := true
		if err := tenantStore.Set(orgID, &tenant.OrgConfig{
			MCP: &tenant.MCPOrgConfig{
				Enabled: true,
				Access:  &tenant.MCPAccessConfig{Default: "allow"},
				VirtualServers: map[string]*tenant.MCPVirtualServerConfig{
					"default": {
						Members: []string{"fagi.exa"},
						Access:  &tenant.MCPVirtualServerAccess{DefaultForOrg: &orgDefault},
					},
				},
			},
		}); err != nil {
			t.Fatalf("tenantStore.Set: %v", err)
		}
	}

	metricsReg := metrics.NewRegistry()
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)

	srv := server.New(cfg, "", registry, pipeline.NewEngine(), keyStore, nil, nil, metricsReg, &mdb, tenantStore, nil, redisClient)
	t.Cleanup(func() {
		if m := srv.MCP(); m != nil {
			m.Close()
		}
	})

	keySpend := ks.NewSpend(redisstate.NewBudgetStore(redisClient, prefix+"budget:"))
	d := &wiringDeps{
		cfg:           cfg,
		redis:         redisClient,
		stateRedis:    redisClient,
		keyStore:      keyStore,
		keyScopeSpend: keySpend,
		orgLedger:     orgLedger,
		metrics:       metricsReg,
		server:        srv,
		ctx:           ctx,
	}
	if err := runMCPWiring(d, mcpWiringOrder); err != nil {
		t.Fatalf("runMCPWiring: %v", err)
	}
	if err := d.startServerWiring(); err != nil {
		t.Fatalf("startServerWiring: %v", err)
	}

	m := srv.MCP()
	if runGuard != nil {
		deps := *m.Deps()
		deps.RunGuard = runGuard
		m.SetDeps(deps)
	}

	holder, _ := m.Deps().Credits.(*mcpOrgCreditsHolder)
	return &p0GatewayInstance{
		srv:     srv,
		deps:    d,
		metrics: metricsReg,
		holder:  holder,
		cancel:  cancel,
	}
}

func p0PostMCP(m *mcp.Server, rawKey, sessionID string, msg *mcp.Message) *httptest.ResponseRecorder {
	body, _ := json.Marshal(msg)
	req := httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	if rawKey != "" {
		req.Header.Set("Authorization", "Bearer "+rawKey)
	}
	if sessionID != "" {
		req.Header.Set("Mcp-Session-Id", sessionID)
	}
	w := httptest.NewRecorder()
	m.HandlePost(w, req)
	return w
}

func p0InitSessionAndFindTool(t *testing.T, m *mcp.Server, rawKey string) (sessionID string, toolName string) {
	t.Helper()
	initParams, _ := json.Marshal(map[string]any{
		"protocolVersion": "2025-11-25",
		"capabilities":    map[string]any{},
		"clientInfo":      map[string]any{"name": "p0-test", "version": "1.0"},
	})
	w := p0PostMCP(m, rawKey, "", &mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  mcp.MethodInitialize,
		Params:  initParams,
	})
	if w.Code != http.StatusOK {
		t.Fatalf("initialize status = %d: %s", w.Code, w.Body.String())
	}
	sessionID = w.Header().Get("Mcp-Session-Id")
	if sessionID == "" {
		t.Fatalf("missing Mcp-Session-Id header")
	}
	wList := p0PostMCP(m, rawKey, sessionID, &mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`2`),
		Method:  mcp.MethodToolsList,
	})
	if wList.Code != http.StatusOK {
		t.Fatalf("tools/list status = %d: %s", wList.Code, wList.Body.String())
	}
	var resp struct {
		Result struct {
			Tools []struct {
				Name string `json:"name"`
			} `json:"tools"`
		} `json:"result"`
		Error *mcp.RPCError `json:"error"`
	}
	if err := json.Unmarshal(wList.Body.Bytes(), &resp); err != nil || resp.Error != nil || len(resp.Result.Tools) == 0 {
		t.Fatalf("tools/list parse failed: body=%s err=%v", wList.Body.String(), err)
	}
	return sessionID, resp.Result.Tools[0].Name
}

func p0CallTool(m *mcp.Server, rawKey, sessionID, toolName string, reqID int) *httptest.ResponseRecorder {
	params, _ := json.Marshal(mcp.ToolCallParams{
		Name:      toolName,
		Arguments: map[string]any{"q": "hello"},
	})
	return p0PostMCP(m, rawKey, sessionID, &mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(fmt.Sprintf("%d", reqID)),
		Method:  mcp.MethodToolsCall,
		Params:  params,
	})
}

// AC1, AC2, AC6: Real tools/call through method_tools.go:13 proving:
// - Redis-backed restart-durable settle retry and startup replay
// - Redis-backed restart-durable void retry and startup replay
// - Prometheus counters for settle/void failures and clamped platform_loss_micros
// - Alert rule YAML validates and matches emitted metrics
func TestP0_ToolsCallRestartDurableSettleAndVoidWithPrometheus(t *testing.T) {
	redisClient, prefix := p0TestRedis(t)

	// 1. Restart-durable Settle via real tools/call
	t.Run("settle_survives_restart_and_replays", func(t *testing.T) {
		up, calls := p0MockMCPUpstream(t, nil)
		baseStore := redisstate.NewManagedCreditStore(redisClient, prefix+"settle:")
		flaky := &p0FlakyLedger{Ledger: baseStore}
		flaky.failSettle.Store(true)
		orgLedger := creditsplugin.NewOrgLedger(flaky)
		if _, err := orgLedger.Grant(context.Background(), "org-p0-settle", billing.GrantPush{
			GrantedTotalMicros: 100_000,
			Version:            1,
		}); err != nil {
			t.Fatalf("Grant: %v", err)
		}

		keyStore := auth.NewKeyStore(config.DefaultConfig().Auth)
		_, rawKey := keyStore.Create("p0-settle-key", "user-1", nil, nil, map[string]string{"org_id": "org-p0-settle"})

		gw1 := p0BuildWiredGateway(t, redisClient, prefix+"settle:", keyStore, orgLedger, "org-p0-settle", up.URL, nil)
		sid, toolName := p0InitSessionAndFindTool(t, gw1.srv.MCP(), rawKey)
		w := p0CallTool(gw1.srv.MCP(), rawKey, sid, toolName, 10)
		if calls.Load() != 1 {
			t.Fatalf("expected upstream call=1, got %d (body=%s)", calls.Load(), w.Body.String())
		}
		if !strings.Contains(w.Body.String(), "managed_billing_settlement_pending") {
			t.Fatalf("expected managed_billing_settlement_pending in response, got %d: %s", w.Code, w.Body.String())
		}
		if got := gw1.holder.PendingCount(); got != 1 {
			t.Fatalf("PendingCount before restart = %d, want 1", got)
		}
		rendered := gw1.metrics.Render()
		if !strings.Contains(rendered, `agentcc_mcp_credit_settlement_failures_total{op="settle",phase="initial"} 1`) {
			t.Fatalf("missing settle failure metric:\n%s", rendered)
		}

		// Simulate gateway shutdown & restart onto the same Redis with recovered ledger.
		gw1.cancel()
		flaky.failSettle.Store(false)
		recoveredLedger := creditsplugin.NewOrgLedger(redisstate.NewManagedCreditStore(redisClient, prefix+"settle:"))
		gw2 := p0BuildWiredGateway(t, redisClient, prefix+"settle:", keyStore, recoveredLedger, "org-p0-settle", up.URL, nil)
		if got := gw2.holder.PendingCount(); got != 0 {
			t.Fatalf("PendingCount after restart replay = %d, want 0", got)
		}
		acct, err := recoveredLedger.Account(context.Background(), "org-p0-settle")
		if err != nil {
			t.Fatalf("Account: %v", err)
		}
		if acct.SpentMicros != 5000 || acct.HeldMicros != 0 {
			t.Fatalf("post-restart account = spent:%d held:%d, want spent:5000 held:0", acct.SpentMicros, acct.HeldMicros)
		}
	})

	// 2. Restart-durable Void via real tools/call (aborted at RunGuard after reserveCredits)
	t.Run("void_survives_restart_and_replays", func(t *testing.T) {
		up, calls := p0MockMCPUpstream(t, nil)
		baseStore := redisstate.NewManagedCreditStore(redisClient, prefix+"void:")
		flaky := &p0FlakyLedger{Ledger: baseStore}
		flaky.failVoid.Store(true)
		orgLedger := creditsplugin.NewOrgLedger(flaky)
		if _, err := orgLedger.Grant(context.Background(), "org-p0-void", billing.GrantPush{
			GrantedTotalMicros: 100_000,
			Version:            1,
		}); err != nil {
			t.Fatalf("Grant: %v", err)
		}

		keyStore := auth.NewKeyStore(config.DefaultConfig().Auth)
		_, rawKey := keyStore.Create("p0-void-key", "user-1", nil, nil, map[string]string{"org_id": "org-p0-void"})

		gw1 := p0BuildWiredGateway(t, redisClient, prefix+"void:", keyStore, orgLedger, "org-p0-void", up.URL, p0DenyRunGuard{})
		sid, toolName := p0InitSessionAndFindTool(t, gw1.srv.MCP(), rawKey)
		w := p0CallTool(gw1.srv.MCP(), rawKey, sid, toolName, 11)
		if calls.Load() != 0 {
			t.Fatalf("blocked call must not dispatch upstream, got %d", calls.Load())
		}
		if !strings.Contains(w.Body.String(), "run_guard_blocked") {
			t.Fatalf("expected run_guard_blocked denial, got %d: %s", w.Code, w.Body.String())
		}
		if got := gw1.holder.PendingCount(); got != 1 {
			t.Fatalf("PendingCount after failed void = %d, want 1", got)
		}
		rendered := gw1.metrics.Render()
		if !strings.Contains(rendered, `agentcc_mcp_credit_settlement_failures_total{op="void",phase="initial"} 1`) {
			t.Fatalf("missing void failure metric:\n%s", rendered)
		}

		// Simulate restart onto the same Redis with recovered ledger.
		gw1.cancel()
		flaky.failVoid.Store(false)
		recoveredLedger := creditsplugin.NewOrgLedger(redisstate.NewManagedCreditStore(redisClient, prefix+"void:"))
		gw2 := p0BuildWiredGateway(t, redisClient, prefix+"void:", keyStore, recoveredLedger, "org-p0-void", up.URL, nil)
		if got := gw2.holder.PendingCount(); got != 0 {
			t.Fatalf("PendingCount after void restart replay = %d, want 0", got)
		}
		acct, err := recoveredLedger.Account(context.Background(), "org-p0-void")
		if err != nil {
			t.Fatalf("Account: %v", err)
		}
		if acct.HeldMicros != 0 || acct.SpentMicros != 0 {
			t.Fatalf("post-void account = spent:%d held:%d, want spent:0 held:0", acct.SpentMicros, acct.HeldMicros)
		}
	})

	// 3. Clamped platform_loss_micros Prometheus metrics via real tools/call + alert YAML verification
	t.Run("clamped_platform_loss_emits_metrics_and_matches_alerts", func(t *testing.T) {
		orgLedger := creditsplugin.NewOrgLedger(redisstate.NewManagedCreditStore(redisClient, prefix+"clamp:"))
		if _, err := orgLedger.Grant(context.Background(), "org-p0-clamp", billing.GrantPush{
			GrantedTotalMicros: 10_000,
			Version:            1,
		}); err != nil {
			t.Fatalf("Grant: %v", err)
		}

		// While the 5,000-micro tool call is in-flight, advance settled spend floor to 8,000,
		// leaving only 2,000 micros room and forcing a 3,000-micro clamp at settle.
		up, _ := p0MockMCPUpstream(t, func() {
			_, _ = orgLedger.Grant(context.Background(), "org-p0-clamp", billing.GrantPush{
				GrantedTotalMicros:      10_000,
				Version:                 2,
				SettledSpendFloorMicros: 8_000,
			})
		})

		keyStore := auth.NewKeyStore(config.DefaultConfig().Auth)
		_, rawKey := keyStore.Create("p0-clamp-key", "user-1", nil, nil, map[string]string{"org_id": "org-p0-clamp"})

		gw := p0BuildWiredGateway(t, redisClient, prefix+"clamp:", keyStore, orgLedger, "org-p0-clamp", up.URL, nil)
		sid, toolName := p0InitSessionAndFindTool(t, gw.srv.MCP(), rawKey)
		w := p0CallTool(gw.srv.MCP(), rawKey, sid, toolName, 12)
		if w.Code != http.StatusOK || strings.Contains(w.Body.String(), `"error"`) {
			t.Fatalf("unexpected tools/call response: %d %s", w.Code, w.Body.String())
		}

		rendered := gw.metrics.Render()
		if !strings.Contains(rendered, "agentcc_mcp_credit_clamped_total 1") {
			t.Fatalf("missing clamped counter in metrics:\n%s", rendered)
		}
		if !strings.Contains(rendered, "agentcc_mcp_platform_loss_micros_total 3000") {
			t.Fatalf("missing platform_loss_micros counter in metrics:\n%s", rendered)
		}

		// Verify alert rule file parses cleanly and references emitted metrics.
		rawAlerts, err := os.ReadFile(filepath.Join("..", "..", "deploy", "mcp-billing-alerts.yaml"))
		if err != nil {
			t.Fatalf("read mcp-billing-alerts.yaml: %v", err)
		}
		var doc struct {
			Groups []struct {
				Name  string `yaml:"name"`
				Rules []struct {
					Alert string `yaml:"alert"`
					Expr  string `yaml:"expr"`
				} `yaml:"rules"`
			} `yaml:"groups"`
		}
		if err := yaml.Unmarshal(rawAlerts, &doc); err != nil {
			t.Fatalf("parse mcp-billing-alerts.yaml: %v", err)
		}
		var exprs []string
		for _, g := range doc.Groups {
			for _, r := range g.Rules {
				exprs = append(exprs, r.Expr)
			}
		}
		joined := strings.Join(exprs, "\n")
		for _, want := range []string{
			`agentcc_mcp_credit_settlement_failures_total{op="settle"}`,
			`agentcc_mcp_credit_settlement_failures_total{op="void"}`,
			`agentcc_mcp_platform_loss_micros_total`,
		} {
			if !strings.Contains(joined, want) {
				t.Fatalf("alert rules missing %q:\n%s", want, joined)
			}
		}
	})
}

// AC3 & AC6: Two independent gateway replicas sharing Redis enforce exact
// scoped-key in-flight + settled budget through real tools/call (method_tools.go:13).
func TestP0_ToolsCallMultiReplicaRedisKeyBudgetEnforcement(t *testing.T) {
	redisClient, prefix := p0TestRedis(t)

	orgLedger := creditsplugin.NewOrgLedger(redisstate.NewManagedCreditStore(redisClient, prefix))
	if _, err := orgLedger.Grant(context.Background(), "org-p0-kl", billing.GrantPush{
		GrantedTotalMicros: 1_000_000,
		Version:            1,
	}); err != nil {
		t.Fatalf("Grant: %v", err)
	}

	// Each fagi.exa search call costs 5,000 micros. A $0.008 (8,000 micros) key
	// budget allows 1 call (5,000 <= 8,000) and must deny a 2nd concurrent or
	// sequential call across replicas (5,000 + 5,000 > 8,000).
	const rawSecret = "fagi-p0-shared-key-budget-secret-123456"
	keyStoreA := auth.NewKeyStore(config.DefaultConfig().Auth)
	keyStoreB := auth.NewKeyStore(config.DefaultConfig().Auth)
	meta := map[string]string{
		"org_id":              "org-p0-kl",
		ks.MetaBudgetLimitUSD: "0.008",
		ks.MetaBudgetPeriod:   ks.PeriodDaily,
	}
	sharedSynced := []auth.SyncedKey{{
		ID:        "key-p0-shared",
		Name:      "shared-key",
		Owner:     "user-1",
		KeyHash:   auth.HashKey(rawSecret),
		KeyPrefix: "fagi-p0-shar...",
		Metadata:  meta,
	}}
	if added := keyStoreA.LoadFromHashes(sharedSynced); added != 1 {
		t.Fatalf("LoadFromHashes A added %d, want 1", added)
	}
	if added := keyStoreB.LoadFromHashes(sharedSynced); added != 1 {
		t.Fatalf("LoadFromHashes B added %d, want 1", added)
	}

	entered := make(chan struct{}, 4)
	release := make(chan struct{})
	up, upstreamCalls := p0MockMCPUpstream(t, func() {
		entered <- struct{}{}
		<-release
	})

	repA := p0BuildWiredGateway(t, redisClient, prefix, keyStoreA, orgLedger, "org-p0-kl", up.URL, nil)
	repB := p0BuildWiredGateway(t, redisClient, prefix, keyStoreB, orgLedger, "org-p0-kl", up.URL, nil)

	sidA, toolA := p0InitSessionAndFindTool(t, repA.srv.MCP(), rawSecret)
	sidB, toolB := p0InitSessionAndFindTool(t, repB.srv.MCP(), rawSecret)

	// Start in-flight call on Replica A.
	resA := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		resA <- p0CallTool(repA.srv.MCP(), rawSecret, sidA, toolA, 20)
	}()

	select {
	case <-entered:
	case <-time.After(5 * time.Second):
		t.Fatal("Replica A did not reach upstream in time")
	}

	// While Replica A's 5,000-micro call is still in-flight, Replica B must
	// see the shared Redis in-flight reservation and deny a second 5,000-micro call.
	wB1 := p0CallTool(repB.srv.MCP(), rawSecret, sidB, toolB, 21)
	if !strings.Contains(wB1.Body.String(), "budget") {
		t.Fatalf("Replica B should deny while Replica A is in flight, got %d: %s", wB1.Code, wB1.Body.String())
	}
	if got := upstreamCalls.Load(); got != 1 {
		t.Fatalf("expected only 1 upstream call while Replica A in flight, got %d", got)
	}

	// Let Replica A complete and record 5,000 micros into shared Redis spend.
	close(release)
	wA := <-resA
	if wA.Code != http.StatusOK || strings.Contains(wA.Body.String(), `"error"`) {
		t.Fatalf("Replica A call failed: %d %s", wA.Code, wA.Body.String())
	}

	// Sequential call on Replica B must also be denied (5,000 spent + 5,000 > 8,000).
	wB2 := p0CallTool(repB.srv.MCP(), rawSecret, sidB, toolB, 22)
	if !strings.Contains(wB2.Body.String(), "budget") {
		t.Fatalf("Replica B sequential call should deny after Replica A settled 5000/8000, got %d: %s", wB2.Code, wB2.Body.String())
	}
	if got := upstreamCalls.Load(); got != 1 {
		t.Fatalf("expected total upstream calls=1, got %d", got)
	}

	// Burst concurrency test across BOTH replicas on a fresh key: at most 1 call admitted.
	const burstKeySecret = "fagi-p0-burst-key-budget-secret-123456"
	burstSynced := []auth.SyncedKey{{
		ID:        "key-p0-burst",
		Name:      "burst-key",
		Owner:     "user-1",
		KeyHash:   auth.HashKey(burstKeySecret),
		KeyPrefix: "fagi-p0-burs...",
		Metadata:  meta,
	}}
	for _, st := range []*auth.KeyStore{keyStoreA, keyStoreB} {
		if added := st.LoadFromHashes(burstSynced); added != 1 {
			t.Fatalf("LoadFromHashes burst added %d, want 1", added)
		}
	}
	upBurst, burstCalls := p0MockMCPUpstream(t, nil)
	repBurstA := p0BuildWiredGateway(t, redisClient, prefix+"burst:", keyStoreA, orgLedger, "org-p0-kl", upBurst.URL, nil)
	repBurstB := p0BuildWiredGateway(t, redisClient, prefix+"burst:", keyStoreB, orgLedger, "org-p0-kl", upBurst.URL, nil)
	bSidA, bToolA := p0InitSessionAndFindTool(t, repBurstA.srv.MCP(), burstKeySecret)
	bSidB, bToolB := p0InitSessionAndFindTool(t, repBurstB.srv.MCP(), burstKeySecret)

	const workers = 8
	var wg sync.WaitGroup
	var okCount atomic.Int32
	var deniedCount atomic.Int32
	wg.Add(workers)
	for i := 0; i < workers; i++ {
		go func(idx int) {
			defer wg.Done()
			m := repBurstA.srv.MCP()
			sid, tool := bSidA, bToolA
			if idx%2 == 1 {
				m = repBurstB.srv.MCP()
				sid, tool = bSidB, bToolB
			}
			w := p0CallTool(m, burstKeySecret, sid, tool, 100+idx)
			body := w.Body.String()
			if w.Code == http.StatusOK && strings.Contains(body, "search-ok") &&
				!strings.Contains(body, `"isError":true`) && !strings.Contains(body, `"error"`) {
				okCount.Add(1)
			} else if strings.Contains(body, "budget") {
				deniedCount.Add(1)
			} else {
				t.Errorf("unexpected burst response %d: %s", w.Code, body)
			}
		}(i)
	}
	wg.Wait()
	if got := okCount.Load(); got != 1 {
		t.Fatalf("cross-replica burst admitted %d calls, want exactly 1", got)
	}
	if got := deniedCount.Load(); got != workers-1 {
		t.Fatalf("cross-replica burst denied %d calls, want %d", got, workers-1)
	}
	if got := burstCalls.Load(); got != 1 {
		t.Fatalf("cross-replica burst reached upstream %d times, want 1", got)
	}

	// Verify expired in-flight holds are swept by Redis Lua on subsequent reserves
	// so a crashed replica cannot wedge a key's budget indefinitely.
	store := redisstate.NewMCPKeyInFlightStore(redisClient, prefix+"ttl:")
	t0 := time.Now()
	ok, _, err := store.Reserve(context.Background(), "org-p0-kl", "key-ttl", "crashed-hold", 6000, 8000, 40*time.Millisecond, t0)
	if err != nil || !ok {
		t.Fatalf("initial Reserve: ok=%v err=%v", ok, err)
	}
	// Before TTL expiry, second 5,000 hold exceeds 8,000 room.
	ok2, cur2, err := store.Reserve(context.Background(), "org-p0-kl", "key-ttl", "live-hold-1", 5000, 8000, time.Second, t0.Add(10*time.Millisecond))
	if err != nil || ok2 || cur2 != 6000 {
		t.Fatalf("pre-expiry Reserve = ok:%v cur:%d err:%v, want false/6000/nil", ok2, cur2, err)
	}
	// After TTL expiry, Lua sweeps crashed-hold and admits 5,000 hold.
	ok3, cur3, err := store.Reserve(context.Background(), "org-p0-kl", "key-ttl", "live-hold-2", 5000, 8000, time.Second, t0.Add(60*time.Millisecond))
	if err != nil || !ok3 || cur3 != 5000 {
		t.Fatalf("post-expiry Reserve = ok:%v cur:%d err:%v, want true/5000/nil", ok3, cur3, err)
	}
}
