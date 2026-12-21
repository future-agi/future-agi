package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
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
		server:        srv,
	}
	if err := runMCPWiring(d, mcpWiringOrder); err != nil {
		t.Fatalf("runMCPWiring: %v", err)
	}
	d.metrics = metricsReg
	d.ctx = ctx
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

func p0ExaCallBilledMicros(t *testing.T) int64 {
	t.Helper()
	card, ok := mcp.DefaultManagedToolPriceTable().Lookup("fagi.exa", "search")
	if !ok {
		t.Fatal("DefaultManagedToolPriceTable missing fagi.exa/search card")
	}
	_, billed, _ := card.ComputeCosts(1)
	if billed <= 0 {
		t.Fatalf("expected positive billed micros for fagi.exa/search, got %d", billed)
	}
	return billed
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
		exaCost := p0ExaCallBilledMicros(t)
		grantedMicros := max(int64(100_000), exaCost*20)
		if _, err := orgLedger.Grant(context.Background(), "org-p0-settle", billing.GrantPush{
			GrantedTotalMicros: grantedMicros,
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
		if acct.SpentMicros != exaCost || acct.HeldMicros != 0 {
			t.Fatalf("post-restart account = spent:%d held:%d, want spent:%d held:0", acct.SpentMicros, acct.HeldMicros, exaCost)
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
		exaCost := p0ExaCallBilledMicros(t)
		room := (exaCost * 2) / 5
		if room <= 0 || room >= exaCost {
			room = exaCost - 1
		}
		if room <= 0 {
			t.Fatalf("exaCost %d too small to test clamping", exaCost)
		}
		granted := exaCost * 2
		floor := granted - room
		wantLoss := exaCost - room

		orgLedger := creditsplugin.NewOrgLedger(redisstate.NewManagedCreditStore(redisClient, prefix+"clamp:"))
		if _, err := orgLedger.Grant(context.Background(), "org-p0-clamp", billing.GrantPush{
			GrantedTotalMicros: granted,
			Version:            1,
		}); err != nil {
			t.Fatalf("Grant: %v", err)
		}

		// While the tool call is in-flight, advance settled spend floor so only room
		// micros remain, forcing a deterministic wantLoss clamp at settle.
		up, _ := p0MockMCPUpstream(t, func() {
			_, _ = orgLedger.Grant(context.Background(), "org-p0-clamp", billing.GrantPush{
				GrantedTotalMicros:      granted,
				Version:                 2,
				SettledSpendFloorMicros: floor,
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
		wantLossLine := fmt.Sprintf("agentcc_mcp_platform_loss_micros_total %d", wantLoss)
		if !strings.Contains(rendered, wantLossLine) {
			t.Fatalf("missing %q in metrics:\n%s", wantLossLine, rendered)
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
			`agentcc_mcp_credit_settlement_dead_letter_total`,
			`agentcc_mcp_credit_settlement_corrupt_total`,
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
	exaCostGrant := max(int64(1_000_000), p0ExaCallBilledMicros(t)*20)
	if _, err := orgLedger.Grant(context.Background(), "org-p0-kl", billing.GrantPush{
		GrantedTotalMicros: exaCostGrant,
		Version:            1,
	}); err != nil {
		t.Fatalf("Grant: %v", err)
	}

	// Derive key budget dynamically from the active fagi.exa/search price card so
	// it admits exactly 1 call (exaCost <= budgetMicros) and denies a 2nd
	// concurrent or sequential call across replicas (2*exaCost > budgetMicros).
	exaCost := p0ExaCallBilledMicros(t)
	budgetMicros := exaCost + exaCost/2
	if budgetMicros >= exaCost*2 {
		budgetMicros = exaCost
	}
	budgetUSD := fmt.Sprintf("%.6f", float64(budgetMicros)/1_000_000.0)

	const rawSecret = "fagi-p0-shared-key-budget-secret-123456"
	keyStoreA := auth.NewKeyStore(config.DefaultConfig().Auth)
	keyStoreB := auth.NewKeyStore(config.DefaultConfig().Auth)
	meta := map[string]string{
		"org_id":              "org-p0-kl",
		ks.MetaBudgetLimitUSD: budgetUSD,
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
		t.Fatalf("Replica B sequential call should deny after Replica A settled %d/%d, got %d: %s", exaCost, budgetMicros, wB2.Code, wB2.Body.String())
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

type p0FaultyPendingStore struct {
	inner     *redisstate.MCPPendingSettlementStore
	failReads atomic.Int32
	failSaves atomic.Int32
}

func (s *p0FaultyPendingStore) Save(ctx context.Context, field string, payload []byte) error {
	if rem := s.failSaves.Load(); rem > 0 && s.failSaves.CompareAndSwap(rem, rem-1) {
		return errors.New("simulated pending Save failure")
	}
	return s.inner.Save(ctx, field, payload)
}

func (s *p0FaultyPendingStore) Len(ctx context.Context) (int64, error) {
	if rem := s.failReads.Load(); rem > 0 {
		return 0, errors.New("simulated pending HLEN failure")
	}
	return s.inner.Len(ctx)
}

func (s *p0FaultyPendingStore) All(ctx context.Context) (map[string]string, error) {
	if rem := s.failReads.Load(); rem > 0 {
		s.failReads.Add(-1)
		return nil, errors.New("simulated pending HGETALL failure")
	}
	return s.inner.All(ctx)
}

func (s *p0FaultyPendingStore) Delete(ctx context.Context, field string) error {
	return s.inner.Delete(ctx, field)
}

func (s *p0FaultyPendingStore) DeadLetter(ctx context.Context, field string, payload []byte) error {
	return s.inner.DeadLetter(ctx, field, payload)
}

func p0WaitLoopsStopped(t *testing.T, holder *mcpOrgCreditsHolder) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		holder.pendingMu.Lock()
		active := holder.retryActive || holder.sweepActive
		holder.pendingMu.Unlock()
		if !active {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatal("timed out waiting for retryLoop/sweepLoop to exit after ctx cancel")
}

func TestP0_DurablePendingSurvivesUnreadableStoreAndCrossReplicaSweep(t *testing.T) {
	redisClient, prefix := p0TestRedis(t)

	t.Run("unreadable_store_keeps_retry_loop_alive_and_replays", func(t *testing.T) {
		baseStore := redisstate.NewManagedCreditStore(redisClient, prefix+"unread:")
		orgLedger := creditsplugin.NewOrgLedger(baseStore)
		if _, err := orgLedger.Grant(context.Background(), "org-unread", billing.GrantPush{
			GrantedTotalMicros: 100_000,
			Version:            1,
		}); err != nil {
			t.Fatalf("Grant: %v", err)
		}
		hold, denial := (&mcpOrgCreditsHolder{ledger: orgLedger, holdTTL: time.Minute}).Hold(&mcp.CallContext{
			RequestID:  "req-unread-1",
			ToolCallID: "hold-unread-1",
			Principal:  mcp.Principal{OrgID: "org-unread", KeyID: "k1"},
			Upstream:   mcp.UpstreamRef{ServerID: "fagi.exa", Managed: true},
			Tool:       mcp.ToolRef{UpstreamName: "search"},
		}, 4000)
		if denial != nil || hold == nil {
			t.Fatalf("Hold failed: %+v", denial)
		}

		// Persist durable pending entry into Redis directly (simulating prior replica crash).
		realPending := redisstate.NewMCPPendingSettlementStore(redisClient, prefix+"unread:")
		rec := billing.Settlement{
			Kind:           billing.KindSpend,
			RequestID:      "req-unread-1",
			IdempotencyKey: "hold-unread-1",
			OrgID:          "org-unread",
			APIKeyID:       "k1",
			BilledMicros:   4000,
			UpstreamMicros: 4000,
			HoldMicros:     4000,
			Provider:       "fagi.exa",
			Model:          "search",
			CostSource:     "price_card",
			ChargeState:    "priced",
			Product:        "tool",
			Dimension:      "mcp_managed_calls",
			Quantity:       "1",
			Unit:           "call",
			TsMs:           time.Now().UnixMilli(),
		}
		raw, err := json.Marshal(durableMCPSettlement{
			OrgID:         "org-unread",
			HoldID:        "hold-unread-1",
			Rec:           rec,
			FirstSeenAtMs: time.Now().UnixMilli(),
		})
		if err != nil {
			t.Fatalf("Marshal: %v", err)
		}
		if err := realPending.Save(context.Background(), pendingSettlementField("org-unread", "hold-unread-1"), raw); err != nil {
			t.Fatalf("Save: %v", err)
		}

		// Store is unreadable for startup + first retry tick, then becomes readable.
		faulty := &p0FaultyPendingStore{inner: realPending}
		faulty.failReads.Store(2)

		ctx, cancel := context.WithCancel(context.Background())
		holder := &mcpOrgCreditsHolder{
			ledger:        orgLedger,
			holdTTL:       time.Minute,
			pendingStore:  faulty,
			retryInterval: 15 * time.Millisecond,
			sweepInterval: time.Hour,
		}
		t.Cleanup(func() {
			cancel()
			p0WaitLoopsStopped(t, holder)
		})

		// While unreadable, PendingCount must report -1 (unknown), never 0.
		if got := holder.PendingCount(); got != -1 {
			t.Fatalf("PendingCount while store unreadable = %d, want -1", got)
		}

		// startPendingReplay must NOT return early on unreadable store; it keeps retryLoop alive.
		holder.startPendingReplay(ctx)

		deadline := time.Now().Add(3 * time.Second)
		for time.Now().Before(deadline) {
			if holder.PendingCount() == 0 {
				break
			}
			time.Sleep(10 * time.Millisecond)
		}
		if got := holder.PendingCount(); got != 0 {
			t.Fatalf("PendingCount after store recovered = %d, want 0", got)
		}
		acct, err := orgLedger.Account(context.Background(), "org-unread")
		if err != nil {
			t.Fatalf("Account: %v", err)
		}
		if acct.SpentMicros != 4000 || acct.HeldMicros != 0 {
			t.Fatalf("account after recovery = spent:%d held:%d, want spent:4000 held:0", acct.SpentMicros, acct.HeldMicros)
		}
	})

	t.Run("open_circuit_breaker_at_startup_does_not_strand_entries", func(t *testing.T) {
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatalf("net.Listen: %v", err)
		}
		closedAddr := ln.Addr().String()
		_ = ln.Close()

		openClient, connected, err := redisstate.NewResilientClient(redisstate.Config{
			Address: closedAddr,
			Timeout: 50 * time.Millisecond,
		})
		if err != nil || connected {
			t.Fatalf("expected resilient client with open breaker, connected=%v err=%v", connected, err)
		}
		t.Cleanup(func() { _ = openClient.Close() })

		ctx, cancel := context.WithCancel(context.Background())
		holder := &mcpOrgCreditsHolder{
			ledger:        creditsplugin.NewOrgLedger(billing.NewMemoryLedger()),
			pendingStore:  redisstate.NewMCPPendingSettlementStore(openClient, prefix+"openbreaker:"),
			retryInterval: 20 * time.Millisecond,
			sweepInterval: 20 * time.Millisecond,
		}
		t.Cleanup(func() {
			cancel()
			p0WaitLoopsStopped(t, holder)
		})

		if got := holder.PendingCount(); got != -1 {
			t.Fatalf("PendingCount with open circuit breaker = %d, want -1", got)
		}
		holder.startPendingReplay(ctx)
		holder.pendingMu.Lock()
		retryStarted := holder.retryActive
		sweepStarted := holder.sweepActive
		holder.pendingMu.Unlock()
		if !retryStarted || !sweepStarted {
			t.Fatalf("expected retryActive && sweepActive on open breaker startup, got retry=%v sweep=%v", retryStarted, sweepStarted)
		}
	})

	t.Run("cross_replica_periodic_sweep_replays_without_local_failure", func(t *testing.T) {
		baseStore := redisstate.NewManagedCreditStore(redisClient, prefix+"sweep:")
		orgLedger := creditsplugin.NewOrgLedger(baseStore)
		if _, err := orgLedger.Grant(context.Background(), "org-sweep", billing.GrantPush{
			GrantedTotalMicros: 100_000,
			Version:            1,
		}); err != nil {
			t.Fatalf("Grant: %v", err)
		}
		hold, denial := (&mcpOrgCreditsHolder{ledger: orgLedger, holdTTL: time.Minute}).Hold(&mcp.CallContext{
			RequestID:  "req-sweep-1",
			ToolCallID: "hold-sweep-1",
			Principal:  mcp.Principal{OrgID: "org-sweep", KeyID: "k1"},
			Upstream:   mcp.UpstreamRef{ServerID: "fagi.exa", Managed: true},
			Tool:       mcp.ToolRef{UpstreamName: "search"},
		}, 6000)
		if denial != nil || hold == nil {
			t.Fatalf("Hold failed: %+v", denial)
		}

		// Replica B boots cleanly when Redis pending hash is empty (no local failures).
		repBStore := redisstate.NewMCPPendingSettlementStore(redisClient, prefix+"sweep:")
		ctx, cancel := context.WithCancel(context.Background())
		repB := &mcpOrgCreditsHolder{
			ledger:        orgLedger,
			holdTTL:       time.Minute,
			pendingStore:  repBStore,
			retryInterval: 15 * time.Millisecond,
			sweepInterval: 15 * time.Millisecond,
		}
		t.Cleanup(func() {
			cancel()
			p0WaitLoopsStopped(t, repB)
		})
		repB.startPendingReplay(ctx)

		// Later, Replica A persists an entry directly to Redis and disappears without replaying.
		raw, err := json.Marshal(durableMCPSettlement{
			OrgID:  "org-sweep",
			HoldID: "hold-sweep-1",
			Rec: billing.Settlement{
				Kind:           billing.KindSpend,
				RequestID:      "req-sweep-1",
				IdempotencyKey: "hold-sweep-1",
				OrgID:          "org-sweep",
				APIKeyID:       "k1",
				BilledMicros:   6000,
				UpstreamMicros: 6000,
				HoldMicros:     6000,
				Provider:       "fagi.exa",
				Model:          "search",
				CostSource:     "price_card",
				ChargeState:    "priced",
				Product:        "tool",
				Dimension:      "mcp_managed_calls",
				Quantity:       "1",
				Unit:           "call",
				TsMs:           time.Now().UnixMilli(),
			},
			FirstSeenAtMs: time.Now().UnixMilli(),
		})
		if err != nil {
			t.Fatalf("Marshal: %v", err)
		}
		if err := repBStore.Save(context.Background(), pendingSettlementField("org-sweep", "hold-sweep-1"), raw); err != nil {
			t.Fatalf("Save: %v", err)
		}

		deadline := time.Now().Add(3 * time.Second)
		for time.Now().Before(deadline) {
			if repB.PendingCount() == 0 {
				acct, err := orgLedger.Account(context.Background(), "org-sweep")
				if err == nil && acct.SpentMicros == 6000 && acct.HeldMicros == 0 {
					return
				}
			}
			time.Sleep(10 * time.Millisecond)
		}
		acct, _ := orgLedger.Account(context.Background(), "org-sweep")
		t.Fatalf("Replica B periodic sweep did not replay entry: pending=%d acct=%+v", repB.PendingCount(), acct)
	})
}

type p0CountingLedger struct {
	billing.Ledger
	failSettle atomic.Bool
	settleHits atomic.Int32
}

func (l *p0CountingLedger) Settle(ctx context.Context, org, holdID string, rec billing.Settlement) (billing.SettleResult, error) {
	l.settleHits.Add(1)
	if l.failSettle.Load() {
		return billing.SettleResult{}, errors.New("permanent simulated ledger error")
	}
	return l.Ledger.Settle(ctx, org, holdID, rec)
}

func TestP0_BoundedRetriesBackoffAgeLimitAndDeadLetter(t *testing.T) {
	redisClient, prefix := p0TestRedis(t)

	t.Run("exponential_backoff_and_max_attempts_dead_letter", func(t *testing.T) {
		counting := &p0CountingLedger{Ledger: redisstate.NewManagedCreditStore(redisClient, prefix+"dlq:")}
		counting.failSettle.Store(true)
		orgLedger := creditsplugin.NewOrgLedger(counting)
		if _, err := orgLedger.Grant(context.Background(), "org-dlq", billing.GrantPush{
			GrantedTotalMicros: 100_000,
			Version:            1,
		}); err != nil {
			t.Fatalf("Grant: %v", err)
		}

		var mu sync.Mutex
		now := time.Unix(1_700_000_000, 0)
		nowFn := func() time.Time {
			mu.Lock()
			defer mu.Unlock()
			return now
		}
		advance := func(d time.Duration) {
			mu.Lock()
			now = now.Add(d)
			mu.Unlock()
		}

		pendingStore := redisstate.NewMCPPendingSettlementStore(redisClient, prefix+"dlq:")
		metricsReg := metrics.NewRegistry()
		ctx, cancel := context.WithCancel(context.Background())
		holder := &mcpOrgCreditsHolder{
			ledger:           orgLedger,
			holdTTL:          time.Minute,
			pendingStore:     pendingStore,
			metrics:          metricsReg,
			ctx:              ctx,
			retryInterval:    time.Hour,
			sweepInterval:    time.Hour,
			retryBackoffBase: 100 * time.Millisecond,
			retryBackoffMax:  500 * time.Millisecond,
			maxRetryAttempts: 3,
			nowFn:            nowFn,
		}
		t.Cleanup(func() {
			cancel()
			p0WaitLoopsStopped(t, holder)
		})

		hold, denial := holder.Hold(&mcp.CallContext{
			RequestID:  "req-dlq-1",
			ToolCallID: "hold-dlq-1",
			Principal:  mcp.Principal{OrgID: "org-dlq", KeyID: "k1"},
			Upstream:   mcp.UpstreamRef{ServerID: "fagi.exa", Managed: true},
			Tool:       mcp.ToolRef{UpstreamName: "search"},
		}, 5000)
		if denial != nil || hold == nil {
			t.Fatalf("Hold failed: %+v", denial)
		}
		hold.Settle(5000) // initial attempt fails (settleHits=1) -> queued in Redis with attempts=0

		if got := counting.settleHits.Load(); got != 1 {
			t.Fatalf("initial settleHits = %d, want 1", got)
		}

		// Retry attempt 1 (eligible immediately) -> fails -> next backoff 100ms.
		if rem := holder.FlushPending(context.Background()); rem != 1 {
			t.Fatalf("FlushPending #1 = %d, want 1", rem)
		}
		if got := counting.settleHits.Load(); got != 2 {
			t.Fatalf("settleHits after retry #1 = %d, want 2", got)
		}

		// Inside 100ms backoff window: FlushPending must skip replay!
		advance(50 * time.Millisecond)
		if rem := holder.FlushPending(context.Background()); rem != 1 {
			t.Fatalf("FlushPending inside backoff = %d, want 1", rem)
		}
		if got := counting.settleHits.Load(); got != 2 {
			t.Fatalf("settleHits during backoff = %d, want 2 (must not replay early)", got)
		}

		// Past 100ms backoff: Retry attempt 2 -> fails -> next backoff 200ms.
		advance(60 * time.Millisecond)
		if rem := holder.FlushPending(context.Background()); rem != 1 {
			t.Fatalf("FlushPending #2 = %d, want 1", rem)
		}
		if got := counting.settleHits.Load(); got != 3 {
			t.Fatalf("settleHits after retry #2 = %d, want 3", got)
		}

		// Inside 200ms backoff window: skipped!
		advance(100 * time.Millisecond)
		if rem := holder.FlushPending(context.Background()); rem != 1 {
			t.Fatalf("FlushPending inside 2nd backoff = %d, want 1", rem)
		}
		if got := counting.settleHits.Load(); got != 3 {
			t.Fatalf("settleHits during 2nd backoff = %d, want 3", got)
		}

		// Past 200ms backoff: Retry attempt 3 hits maxRetryAttempts=3 -> moved to dead-letter!
		advance(110 * time.Millisecond)
		if rem := holder.FlushPending(context.Background()); rem != 0 {
			t.Fatalf("FlushPending #3 after dead-letter = %d, want 0", rem)
		}
		if got := counting.settleHits.Load(); got != 4 {
			t.Fatalf("settleHits after retry #3 = %d, want 4", got)
		}

		// Subsequent flushes never touch the ledger again.
		advance(10 * time.Second)
		if rem := holder.FlushPending(context.Background()); rem != 0 {
			t.Fatalf("FlushPending after dead-letter = %d, want 0", rem)
		}
		if got := counting.settleHits.Load(); got != 4 {
			t.Fatalf("settleHits after dead-letter = %d, want 4", got)
		}

		dls, err := pendingStore.DeadLetters(context.Background())
		if err != nil || len(dls) != 1 {
			t.Fatalf("DeadLetters = (%+v, %v), want 1 entry", dls, err)
		}
		var dl deadLetterMCPSettlement
		if err := json.Unmarshal([]byte(dls[pendingSettlementField("org-dlq", "hold-dlq-1")]), &dl); err != nil {
			t.Fatalf("unmarshal dead-letter: %v", err)
		}
		if dl.Reason != "max_attempts" || dl.Attempts != 3 || dl.OrgID != "org-dlq" || dl.HoldID != "hold-dlq-1" {
			t.Fatalf("unexpected dead-letter payload: %+v", dl)
		}
		rendered := metricsReg.Render()
		if !strings.Contains(rendered, `agentcc_mcp_credit_settlement_dead_letter_total{op="settle",reason="max_attempts"} 1`) {
			t.Fatalf("missing dead_letter metric:\n%s", rendered)
		}
	})

	t.Run("age_bound_strictly_below_settled_marker_ttl_prevents_double_charge", func(t *testing.T) {
		if defaultMCPSettlementMaxAge >= billing.SettledMarkerTTL {
			t.Fatalf("defaultMCPSettlementMaxAge (%v) must be strictly below billing.SettledMarkerTTL (%v)", defaultMCPSettlementMaxAge, billing.SettledMarkerTTL)
		}
		clampedHolder := &mcpOrgCreditsHolder{maxRetryAge: 30 * 24 * time.Hour}
		if got := clampedHolder.effectiveMaxAge(); got >= billing.SettledMarkerTTL {
			t.Fatalf("effectiveMaxAge (%v) must stay strictly below SettledMarkerTTL (%v)", got, billing.SettledMarkerTTL)
		}

		counting := &p0CountingLedger{Ledger: redisstate.NewManagedCreditStore(redisClient, prefix+"age:")}
		orgLedger := creditsplugin.NewOrgLedger(counting)
		if _, err := orgLedger.Grant(context.Background(), "org-age", billing.GrantPush{
			GrantedTotalMicros: 100_000,
			Version:            1,
		}); err != nil {
			t.Fatalf("Grant: %v", err)
		}

		// Persist an entry whose first_seen_at_ms is already past defaultMCPSettlementMaxAge
		// (still well under the 7-day SettledMarkerTTL). FlushPending must move it to
		// dead-letter WITHOUT invoking Settle on the ledger (preventing double-charge
		// if an earlier lost-reply settle already ran).
		t0 := time.Unix(1_700_000_000, 0)
		now := t0.Add(defaultMCPSettlementMaxAge + time.Minute)
		pendingStore := redisstate.NewMCPPendingSettlementStore(redisClient, prefix+"age:")
		raw, err := json.Marshal(durableMCPSettlement{
			OrgID:         "org-age",
			HoldID:        "hold-age-1",
			FirstSeenAtMs: t0.UnixMilli(),
			Attempts:      1,
			Rec: billing.Settlement{
				Kind:           billing.KindSpend,
				RequestID:      "req-age-1",
				IdempotencyKey: "hold-age-1",
				OrgID:          "org-age",
				BilledMicros:   5000,
				Provider:       "fagi.exa",
				Model:          "search",
				Product:        "tool",
				TsMs:           t0.UnixMilli(),
			},
		})
		if err != nil {
			t.Fatalf("Marshal: %v", err)
		}
		if err := pendingStore.Save(context.Background(), pendingSettlementField("org-age", "hold-age-1"), raw); err != nil {
			t.Fatalf("Save: %v", err)
		}

		metricsReg := metrics.NewRegistry()
		holder := &mcpOrgCreditsHolder{
			ledger:       orgLedger,
			pendingStore: pendingStore,
			metrics:      metricsReg,
			nowFn:        func() time.Time { return now },
		}
		if rem := holder.FlushPending(context.Background()); rem != 0 {
			t.Fatalf("FlushPending after maxAge = %d, want 0", rem)
		}
		if got := counting.settleHits.Load(); got != 0 {
			t.Fatalf("expected 0 ledger Settle calls once maxAge exceeded, got %d", got)
		}
		dls, err := pendingStore.DeadLetters(context.Background())
		if err != nil || len(dls) != 1 {
			t.Fatalf("DeadLetters = (%+v, %v), want 1 entry", dls, err)
		}
		var dl deadLetterMCPSettlement
		if err := json.Unmarshal([]byte(dls[pendingSettlementField("org-age", "hold-age-1")]), &dl); err != nil {
			t.Fatalf("unmarshal dead-letter: %v", err)
		}
		if dl.Reason != "max_age" {
			t.Fatalf("dead-letter reason = %q, want max_age", dl.Reason)
		}
		if !strings.Contains(metricsReg.Render(), `agentcc_mcp_credit_settlement_dead_letter_total{op="settle",reason="max_age"} 1`) {
			t.Fatalf("missing max_age dead_letter metric:\n%s", metricsReg.Render())
		}
	})
}

type p0TimeoutAfterReserveStore struct {
	inner     *redisstate.MCPKeyInFlightStore
	calls     atomic.Int32
	failFirst atomic.Bool
}

func (s *p0TimeoutAfterReserveStore) Reserve(
	ctx context.Context,
	orgID, keyID, holdID string,
	micros, room int64,
	ttl time.Duration,
	now time.Time,
) (bool, int64, error) {
	s.calls.Add(1)
	if s.failFirst.CompareAndSwap(true, false) {
		// Simulate the Redis Lua script succeeding before the client hit a timeout.
		_, _, _ = s.inner.Reserve(context.Background(), orgID, keyID, holdID, micros, room, ttl, now)
		return false, 0, context.DeadlineExceeded
	}
	return s.inner.Reserve(ctx, orgID, keyID, holdID, micros, room, ttl, now)
}

func (s *p0TimeoutAfterReserveStore) Release(ctx context.Context, orgID, keyID, holdID string) error {
	return s.inner.Release(ctx, orgID, keyID, holdID)
}

func TestP0_BillingHolderPolishFixes(t *testing.T) {
	redisClient, prefix := p0TestRedis(t)

	t.Run("prod_order_sets_holder_ctx_and_cancels_loops", func(t *testing.T) {
		t.Setenv("AGENTCC_MCP_STATE_KEYS", mcpTestStateKey)
		cfg := config.DefaultConfig()
		cfg.MCP.Enabled = true
		cfg.MCP.StateKeys = []string{mcpTestStateKey}
		cfg.Managed.RequireRedis = false

		orgLedger := creditsplugin.NewOrgLedger(billing.NewMemoryLedger())
		keyStore := auth.NewKeyStore(cfg.Auth)
		srv := newWiringServer(t, true)
		metricsReg := metrics.NewRegistry()

		// Exactly match main.go:501 (d.ctx == nil during runWiring) then main.go:696 (d.ctx set before startServerWiring).
		d := &wiringDeps{
			cfg:           cfg,
			redis:         redisClient,
			stateRedis:    redisClient,
			keyStore:      keyStore,
			keyScopeSpend: ks.NewSpend(redisstate.NewBudgetStore(redisClient, prefix+"ctxorder:")),
			orgLedger:     orgLedger,
			server:        srv,
		}
		if err := runMCPWiring(d, mcpWiringOrder); err != nil {
			t.Fatalf("runMCPWiring: %v", err)
		}
		ctx, cancel := context.WithCancel(context.Background())
		d.metrics = metricsReg
		d.ctx = ctx
		if err := d.startServerWiring(); err != nil {
			t.Fatalf("startServerWiring: %v", err)
		}
		holder, _ := srv.MCP().Deps().Credits.(*mcpOrgCreditsHolder)
		if holder == nil {
			t.Fatal("expected *mcpOrgCreditsHolder")
		}
		if gotCtx := holder.baseContext(); gotCtx != ctx {
			t.Fatalf("holder ctx was not updated from d.ctx in afterServer")
		}
		holder.pendingMu.Lock()
		sweepRunning := holder.sweepActive
		holder.pendingMu.Unlock()
		if !sweepRunning {
			t.Fatalf("expected sweepActive == true after startPendingReplay")
		}
		cancel()
		p0WaitLoopsStopped(t, holder)
	})

	t.Run("promote_in_memory_to_redis_counts_single_failure_per_tick", func(t *testing.T) {
		flaky := &p0FlakyLedger{Ledger: redisstate.NewManagedCreditStore(redisClient, prefix+"promote:")}
		flaky.failSettle.Store(true)
		orgLedger := creditsplugin.NewOrgLedger(flaky)
		if _, err := orgLedger.Grant(context.Background(), "org-promote", billing.GrantPush{
			GrantedTotalMicros: 100_000,
			Version:            1,
		}); err != nil {
			t.Fatalf("Grant: %v", err)
		}

		faulty := &p0FaultyPendingStore{inner: redisstate.NewMCPPendingSettlementStore(redisClient, prefix+"promote:")}
		faulty.failSaves.Store(1) // initial enqueuePending falls back to in-memory

		metricsReg := metrics.NewRegistry()
		ctx, cancel := context.WithCancel(context.Background())
		holder := &mcpOrgCreditsHolder{
			ledger:        orgLedger,
			holdTTL:       time.Minute,
			pendingStore:  faulty,
			metrics:       metricsReg,
			ctx:           ctx,
			retryInterval: time.Hour,
			sweepInterval: time.Hour,
		}
		t.Cleanup(func() {
			cancel()
			p0WaitLoopsStopped(t, holder)
		})

		hold, denial := holder.Hold(&mcp.CallContext{
			RequestID:  "req-promote-1",
			ToolCallID: "hold-promote-1",
			Principal:  mcp.Principal{OrgID: "org-promote", KeyID: "k1"},
			Upstream:   mcp.UpstreamRef{ServerID: "fagi.exa", Managed: true},
			Tool:       mcp.ToolRef{UpstreamName: "search"},
		}, 5000)
		if denial != nil || hold == nil {
			t.Fatalf("Hold failed: %+v", denial)
		}
		hold.Settle(5000)

		holder.pendingMu.Lock()
		memLen := len(holder.pending)
		holder.pendingMu.Unlock()
		if memLen != 1 {
			t.Fatalf("expected 1 item in in-memory fallback, got %d", memLen)
		}

		// Now Redis Save works while ledger still fails: FlushPending promotes to Redis
		// and must record ONLY 1 retry failure for this tick (not 2).
		if rem := holder.FlushPending(context.Background()); rem != 1 {
			t.Fatalf("FlushPending = %d, want 1", rem)
		}
		rendered := metricsReg.Render()
		if !strings.Contains(rendered, `agentcc_mcp_credit_settlement_failures_total{op="settle",phase="retry"} 1`) {
			t.Fatalf("expected exactly 1 retry failure on promote, got:\n%s", rendered)
		}
		entries, err := faulty.inner.All(context.Background())
		if err != nil || len(entries) != 1 {
			t.Fatalf("promoted entries = (%+v, %v), want 1", entries, err)
		}
		var rec durableMCPSettlement
		if err := json.Unmarshal([]byte(entries[pendingSettlementField("org-promote", "hold-promote-1")]), &rec); err != nil {
			t.Fatalf("unmarshal promoted: %v", err)
		}
		if rec.Attempts != 1 {
			t.Fatalf("promoted Attempts = %d, want 1", rec.Attempts)
		}
	})

	t.Run("corrupt_durable_entry_emits_metric_and_quarantines", func(t *testing.T) {
		store := redisstate.NewMCPPendingSettlementStore(redisClient, prefix+"corrupt:")
		if err := store.Save(context.Background(), "org-corrupt\x00hold-bad", []byte("{not-json")); err != nil {
			t.Fatalf("Save corrupt: %v", err)
		}
		metricsReg := metrics.NewRegistry()
		holder := &mcpOrgCreditsHolder{
			ledger:       creditsplugin.NewOrgLedger(billing.NewMemoryLedger()),
			pendingStore: store,
			metrics:      metricsReg,
		}
		if rem := holder.FlushPending(context.Background()); rem != 0 {
			t.Fatalf("FlushPending after corrupt quarantine = %d, want 0", rem)
		}
		rendered := metricsReg.Render()
		if !strings.Contains(rendered, "agentcc_mcp_credit_settlement_corrupt_total 1") {
			t.Fatalf("missing corrupt metric:\n%s", rendered)
		}
		dls, err := store.DeadLetters(context.Background())
		if err != nil || len(dls) != 1 || !strings.Contains(dls["org-corrupt\x00hold-bad"], "{not-json") {
			t.Fatalf("expected raw corrupt entry quarantined in dead-letter, got (%+v, %v)", dls, err)
		}
	})

	t.Run("key_limits_reserve_error_releases_hold_cleanly", func(t *testing.T) {
		keyStore := auth.NewKeyStore(config.DefaultConfig().Auth)
		const secret = "fagi-polish-kl-release-secret-123456"
		synced := []auth.SyncedKey{{
			ID:        "key-polish-rel",
			Name:      "polish-rel",
			Owner:     "user-1",
			KeyHash:   auth.HashKey(secret),
			KeyPrefix: "fagi-pol...",
			Metadata: map[string]string{
				"org_id":              "org-kl-rel",
				ks.MetaBudgetLimitUSD: "0.008",
				ks.MetaBudgetPeriod:   ks.PeriodDaily,
			},
		}}
		if added := keyStore.LoadFromHashes(synced); added != 1 {
			t.Fatalf("LoadFromHashes added %d", added)
		}

		realInFlight := redisstate.NewMCPKeyInFlightStore(redisClient, prefix+"klrel:")
		flakyInFlight := &p0TimeoutAfterReserveStore{inner: realInFlight}
		flakyInFlight.failFirst.Store(true)

		holder := &mcpKeyLimitsHolder{
			keys:          keyStore,
			spend:         ks.NewSpend(redisstate.NewBudgetStore(redisClient, prefix+"klrel:budget:")),
			inFlightStore: flakyInFlight,
			holdTTL:       time.Minute,
			inFlight:      make(map[string]int64),
		}

		cc := &mcp.CallContext{
			RequestID:  "req-kl-rel-1",
			ToolCallID: "tc-kl-rel-1",
			Principal:  mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-kl-rel", KeyID: "key-polish-rel"},
		}
		if _, d := holder.Hold(cc, 5000); d == nil || d.HTTPStatus != http.StatusServiceUnavailable {
			t.Fatalf("expected 503 denial on Reserve error, got %+v", d)
		}
		// Because Reserve error called Release cleanly, the entire 8,000 budget is still free
		// and a second 5,000 call succeeds immediately instead of waiting for TTL.
		hold2, d2 := holder.Hold(cc, 5000)
		if d2 != nil || hold2 == nil {
			t.Fatalf("second Hold after Reserve-error Release failed (hold leaked!): %+v", d2)
		}
		hold2.Void()
	})
}

type p0UnavailableLedger struct {
	billing.Ledger
	outageErr  atomic.Pointer[error]
	settleHits atomic.Int32
}

func (l *p0UnavailableLedger) setOutage(err error) {
	if err == nil {
		l.outageErr.Store(nil)
		return
	}
	l.outageErr.Store(&err)
}

func (l *p0UnavailableLedger) Settle(ctx context.Context, org, holdID string, rec billing.Settlement) (billing.SettleResult, error) {
	l.settleHits.Add(1)
	if p := l.outageErr.Load(); p != nil && *p != nil {
		return billing.SettleResult{}, *p
	}
	return l.Ledger.Settle(ctx, org, holdID, rec)
}

func TestP0_OutageExceedingAttemptWindowAndShutdownDrainDurability(t *testing.T) {
	redisClient, prefix := p0TestRedis(t)

	t.Run("transient_outage_longer_than_attempt_window_settles_on_recovery", func(t *testing.T) {
		outageLedger := &p0UnavailableLedger{Ledger: redisstate.NewManagedCreditStore(redisClient, prefix+"outage:")}
		orgLedger := creditsplugin.NewOrgLedger(outageLedger)
		if _, err := orgLedger.Grant(context.Background(), "org-outage", billing.GrantPush{
			GrantedTotalMicros: 100_000,
			Version:            1,
		}); err != nil {
			t.Fatalf("Grant: %v", err)
		}

		var mu sync.Mutex
		now := time.Unix(1_700_000_000, 0)
		nowFn := func() time.Time {
			mu.Lock()
			defer mu.Unlock()
			return now
		}
		advance := func(d time.Duration) {
			mu.Lock()
			now = now.Add(d)
			mu.Unlock()
		}

		pendingStore := redisstate.NewMCPPendingSettlementStore(redisClient, prefix+"outage:")
		metricsReg := metrics.NewRegistry()
		ctx, cancel := context.WithCancel(context.Background())
		holder := &mcpOrgCreditsHolder{
			ledger:           orgLedger,
			holdTTL:          2 * time.Hour,
			pendingStore:     pendingStore,
			metrics:          metricsReg,
			ctx:              ctx,
			retryInterval:    time.Hour,
			sweepInterval:    time.Hour,
			maxRetryAttempts: 12,
			nowFn:            nowFn,
		}
		t.Cleanup(func() {
			cancel()
			p0WaitLoopsStopped(t, holder)
		})

		hold, denial := holder.Hold(&mcp.CallContext{
			RequestID:  "req-outage-1",
			ToolCallID: "hold-outage-1",
			Principal:  mcp.Principal{OrgID: "org-outage", KeyID: "k1"},
			Upstream:   mcp.UpstreamRef{ServerID: "fagi.exa", Managed: true},
			Tool:       mcp.ToolRef{UpstreamName: "search"},
		}, 5000)
		if denial != nil || hold == nil {
			t.Fatalf("Hold failed: %+v", denial)
		}

		// Simulate Redis / circuit-open outage starting right after Hold and outlasting
		// the 24m (12-attempt) retry window (90m total, flushing every 5m).
		outageLedger.setOutage(fmt.Errorf("%w: %w", billing.ErrUnavailable, redisstate.ErrCircuitOpen))
		hold.Settle(5000)

		for i := 0; i < 18; i++ {
			advance(5 * time.Minute)
			if rem := holder.FlushPending(context.Background()); rem != 1 {
				t.Fatalf("outage tick %d FlushPending = %d, want 1", i, rem)
			}
		}

		dls, err := pendingStore.DeadLetters(context.Background())
		if err != nil || len(dls) != 0 {
			t.Fatalf("unexpected dead-letter during transient outage: (%+v, %v)", dls, err)
		}

		// Recovery: outage clears at 90m; next flush must replay and settle cleanly!
		advance(5 * time.Minute)
		outageLedger.setOutage(nil)
		hitsBeforeRecovery := outageLedger.settleHits.Load()
		if rem := holder.FlushPending(context.Background()); rem != 0 {
			t.Fatalf("recovery FlushPending = %d, want 0", rem)
		}
		if got := outageLedger.settleHits.Load(); got != hitsBeforeRecovery+1 {
			t.Fatalf("settleHits after recovery = %d, want %d", got, hitsBeforeRecovery+1)
		}

		acc, err := orgLedger.Account(context.Background(), "org-outage")
		if err != nil {
			t.Fatalf("Balance: %v", err)
		}
		if acc.SpentMicros != 5000 || acc.AvailableMicros() != 95_000 {
			t.Fatalf("unexpected org balance after recovery: %+v", acc)
		}
		dls, err = pendingStore.DeadLetters(context.Background())
		if err != nil || len(dls) != 0 {
			t.Fatalf("expected 0 dead-letters after recovery, got (%+v, %v)", dls, err)
		}
	})

	t.Run("shutdown_drain_cancelled_base_ctx_still_persists_pending_to_redis", func(t *testing.T) {
		flaky := &p0FlakyLedger{Ledger: redisstate.NewManagedCreditStore(redisClient, prefix+"drain:")}
		orgLedger := creditsplugin.NewOrgLedger(flaky)
		if _, err := orgLedger.Grant(context.Background(), "org-drain", billing.GrantPush{
			GrantedTotalMicros: 100_000,
			Version:            1,
		}); err != nil {
			t.Fatalf("Grant: %v", err)
		}

		pendingStore := redisstate.NewMCPPendingSettlementStore(redisClient, prefix+"drain:")
		syncCtx, syncCancel := context.WithCancel(context.Background())
		holder := &mcpOrgCreditsHolder{
			ledger:       orgLedger,
			holdTTL:      time.Minute,
			pendingStore: pendingStore,
			ctx:          syncCtx,
		}

		hold, denial := holder.Hold(&mcp.CallContext{
			RequestID:  "req-drain-1",
			ToolCallID: "hold-drain-1",
			Principal:  mcp.Principal{OrgID: "org-drain", KeyID: "k1"},
			Upstream:   mcp.UpstreamRef{ServerID: "fagi.exa", Managed: true},
			Tool:       mcp.ToolRef{UpstreamName: "search"},
		}, 4000)
		if denial != nil || hold == nil {
			t.Fatalf("Hold failed: %+v", denial)
		}

		// Simulate main.go cancelling syncCtxBg before srv.Shutdown finishes draining.
		syncCancel()
		flaky.failSettle.Store(true)
		hold.Settle(4000)

		holder.pendingMu.Lock()
		memLen := len(holder.pending)
		holder.pendingMu.Unlock()
		if memLen != 0 {
			t.Fatalf("in-memory pending len = %d, want 0 (must persist to Redis despite cancelled syncCtx)", memLen)
		}

		entries, err := pendingStore.All(context.Background())
		if err != nil || len(entries) != 1 {
			t.Fatalf("durable Redis pending entries = (%+v, %v), want 1", entries, err)
		}

		// Verify restart holder replays and settles the shutdown-drained entry cleanly.
		flaky.failSettle.Store(false)
		ctx2, cancel2 := context.WithCancel(context.Background())
		holder2 := &mcpOrgCreditsHolder{
			ledger:        orgLedger,
			holdTTL:       time.Minute,
			pendingStore:  pendingStore,
			retryInterval: time.Hour,
			sweepInterval: time.Hour,
		}
		holder2.startPendingReplay(ctx2)
		defer func() {
			cancel2()
			p0WaitLoopsStopped(t, holder2)
		}()

		if cnt := holder2.PendingCount(); cnt != 0 {
			t.Fatalf("PendingCount after restart replay = %d, want 0", cnt)
		}
		acc, err := orgLedger.Account(context.Background(), "org-drain")
		if err != nil {
			t.Fatalf("Balance: %v", err)
		}
		if acc.SpentMicros != 4000 || acc.AvailableMicros() != 96_000 {
			t.Fatalf("unexpected org balance after restart replay: %+v", acc)
		}
	})

	t.Run("persisted_entry_at_max_attempts_still_gets_one_recovery_replay", func(t *testing.T) {
		outageLedger := &p0UnavailableLedger{Ledger: redisstate.NewManagedCreditStore(redisClient, prefix+"maxatt:")}
		orgLedger := creditsplugin.NewOrgLedger(outageLedger)
		if _, err := orgLedger.Grant(context.Background(), "org-maxatt", billing.GrantPush{
			GrantedTotalMicros: 100_000,
			Version:            1,
		}); err != nil {
			t.Fatalf("Grant: %v", err)
		}

		hold, denial := (&mcpOrgCreditsHolder{ledger: orgLedger, holdTTL: time.Hour}).Hold(&mcp.CallContext{
			RequestID:  "req-maxatt-1",
			ToolCallID: "hold-maxatt-1",
			Principal:  mcp.Principal{OrgID: "org-maxatt", KeyID: "k1"},
			Upstream:   mcp.UpstreamRef{ServerID: "fagi.exa", Managed: true},
			Tool:       mcp.ToolRef{UpstreamName: "search"},
		}, 5000)
		if denial != nil || hold == nil {
			t.Fatalf("Hold failed: %+v", denial)
		}
		_ = hold

		pendingStore := redisstate.NewMCPPendingSettlementStore(redisClient, prefix+"maxatt:")
		now := time.Unix(1_700_000_000, 0)
		raw, err := json.Marshal(durableMCPSettlement{
			OrgID:         "org-maxatt",
			HoldID:        "hold-maxatt-1",
			Attempts:      defaultMCPSettlementMaxAttempts,
			FirstSeenAtMs: now.Add(-90 * time.Minute).UnixMilli(),
			Rec: billing.Settlement{
				Kind:           billing.KindSpend,
				RequestID:      "req-maxatt-1",
				IdempotencyKey: "hold-maxatt-1",
				OrgID:          "org-maxatt",
				BilledMicros:   5000,
				UpstreamMicros: 5000,
				HoldMicros:     5000,
				Provider:       "fagi.exa",
				Model:          "search",
				Product:        "tool",
				Dimension:      "mcp_managed_calls",
				Quantity:       "1",
				Unit:           "call",
				TsMs:           now.Add(-90 * time.Minute).UnixMilli(),
			},
		})
		if err != nil {
			t.Fatalf("Marshal: %v", err)
		}
		if err := pendingStore.Save(context.Background(), pendingSettlementField("org-maxatt", "hold-maxatt-1"), raw); err != nil {
			t.Fatalf("Save: %v", err)
		}

		holder := &mcpOrgCreditsHolder{
			ledger:       orgLedger,
			pendingStore: pendingStore,
			nowFn:        func() time.Time { return now },
		}
		if rem := holder.FlushPending(context.Background()); rem != 0 {
			t.Fatalf("FlushPending recovery = %d, want 0", rem)
		}
		if got := outageLedger.settleHits.Load(); got != 1 {
			t.Fatalf("settleHits = %d, want 1", got)
		}
		acc, err := orgLedger.Account(context.Background(), "org-maxatt")
		if err != nil {
			t.Fatalf("Account: %v", err)
		}
		if acc.SpentMicros != 5000 {
			t.Fatalf("SpentMicros = %d, want 5000", acc.SpentMicros)
		}
		dls, err := pendingStore.DeadLetters(context.Background())
		if err != nil || len(dls) != 0 {
			t.Fatalf("DeadLetters = (%+v, %v), want empty", dls, err)
		}
	})
}
