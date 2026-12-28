package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/config"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/plugins/spendguard"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

func TestInitMCPBillingWiresToolPricesCreditsSpendGuardAndKeyLimits(t *testing.T) {
	t.Setenv("AGENTCC_MCP_STATE_KEYS", mcpTestStateKey)

	allowRefresh := make(chan struct{})
	var allowOnce sync.Once
	releaseRefresh := func() { allowOnce.Do(func() { close(allowRefresh) }) }

	priceServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/agentcc/internal/mcp/tool-price-cards/" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		if r.Header.Get("X-Agentcc-MCP-Internal") != "test-price-secret" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		select {
		case <-allowRefresh:
		case <-r.Context().Done():
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"schema": "tool-price-card-v1",
			"count":  1,
			"cards": []map[string]any{
				{
					"app_id":          "exa",
					"tool_name":       "",
					"unit":            "search",
					"usd_per_unit":    0.01,
					"markup_bps":      2000,
					"free_on_failure": true,
				},
			},
		})
	}))
	defer priceServer.Close()
	defer releaseRefresh()

	cfg := config.DefaultConfig()
	cfg.MCP.Enabled = true
	cfg.MCP.StateKeys = []string{mcpTestStateKey}
	cfg.MCP.Django.BaseURL = priceServer.URL
	cfg.MCP.Django.InternalTokenSecret = "test-price-secret"
	cfg.MCP.ManagedServers = map[string]config.ManagedMCPServerConfig{
		"exa": {
			URL:           "https://mcp.exa.ai/mcp",
			Transport:     "http",
			CredentialEnv: "TEST_MCP_EXA_KEY",
		},
	}
	t.Setenv("TEST_MCP_EXA_KEY", "exa-platform-secret")
	cfg.Managed.RequireRedis = false

	memLedger := billing.NewMemoryLedger()
	orgLedger := creditsplugin.NewOrgLedger(memLedger)
	orgLedger.SetMicros("org-mcp-bill", 50_000)

	keyStore := auth.NewKeyStore(cfg.Auth)
	keySpend := ks.NewSpend(nil)
	guard := spendguard.NewGuard(redisstate.NewSpendGuardStore(nil, ""), cfg.Managed.SpendGuard)

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	srv := newWiringServer(t, true)
	d := &wiringDeps{
		cfg:           cfg,
		orgLedger:     orgLedger,
		spendGuard:    guard,
		keyStore:      keyStore,
		keyScopeSpend: keySpend,
		ctx:           ctx,
	}

	if err := runMCPWiring(d, mcpWiringOrder); err != nil {
		t.Fatalf("runMCPWiring: %v", err)
	}
	d.server = srv
	if err := d.startServerWiring(); err != nil {
		t.Fatalf("startServerWiring: %v", err)
	}

	deps := srv.MCP().Deps()
	if deps.ToolPrices == nil {
		t.Fatal("expected deps.ToolPrices != nil after MCP wiring")
	}
	if got := deps.ToolPrices.Count(); got < 26 {
		t.Fatalf("expected default price table seeded (>=26 cards), got %d", got)
	}
	releaseRefresh()
	if deps.Credits == nil {
		t.Fatal("expected deps.Credits != nil after MCP wiring")
	}
	if _, ok := deps.Credits.(*mcpOrgCreditsHolder); !ok {
		t.Fatalf("deps.Credits = %T, want *mcpOrgCreditsHolder", deps.Credits)
	}
	if _, ok := deps.SpendGuard.(*mcpSpendGuardHolder); !ok {
		t.Fatalf("deps.SpendGuard = %T, want *mcpSpendGuardHolder", deps.SpendGuard)
	}
	if _, ok := deps.KeyLimits.(*mcpKeyLimitsHolder); !ok {
		t.Fatalf("deps.KeyLimits = %T, want *mcpKeyLimitsHolder", deps.KeyLimits)
	}
	if deps.ManagedServers == nil {
		t.Fatal("expected deps.ManagedServers != nil when cfg.MCP.ManagedServers is configured")
	}
	managedCfgs := deps.ManagedServers.ForOrg("org-mcp-bill")
	if len(managedCfgs) != 1 || managedCfgs[0].ServerID != "fagi.exa" || managedCfgs[0].Auth.Token != "exa-platform-secret" {
		t.Fatalf("unexpected ManagedServers.ForOrg: %+v", managedCfgs)
	}

	// Verify reserve + settle through wired deps.Credits reduces org balance.
	cc := &mcp.CallContext{
		RequestID:  "req-1",
		ToolCallID: "tc-1",
		Principal:  mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-mcp-bill", KeyID: "key-1"},
		Upstream:   mcp.UpstreamRef{ServerID: "fagi.exa", Managed: true},
		Tool:       mcp.ToolRef{ExposedName: "exa__search", UpstreamName: "search"},
		Billing:    mcp.CallBilling{UpstreamMicros: 5000, BilledMicros: 6000, MarkupMicros: 1000, MarkupBps: 2000},
	}
	hold, denial := deps.Credits.Hold(cc, 6000)
	if denial != nil {
		t.Fatalf("unexpected credit hold denial: %+v", denial)
	}
	if got := orgLedger.BalanceMicros("org-mcp-bill"); got != 44_000 {
		t.Fatalf("balance after hold = %d, want 44000", got)
	}
	hold.Settle(6000)
	if got := orgLedger.BalanceMicros("org-mcp-bill"); got != 44_000 {
		t.Fatalf("balance after settle = %d, want 44000", got)
	}
	if dim := mcpExecutionMeterDimension(true); dim != "mcp_managed_calls" {
		t.Fatalf("managed dimension = %q, want mcp_managed_calls", dim)
	}
	if dim := mcpExecutionMeterDimension(false); dim != "mcp_byo_calls" {
		t.Fatalf("byo dimension = %q, want mcp_byo_calls", dim)
	}

	// Verify insufficient balance is rejected fail-closed with 402.
	ccTooBig := &mcp.CallContext{
		RequestID:  "req-2",
		ToolCallID: "tc-2",
		Principal:  mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-mcp-bill", KeyID: "key-1"},
		Upstream:   mcp.UpstreamRef{ServerID: "fagi.exa", Managed: true},
		Tool:       mcp.ToolRef{ExposedName: "exa__search", UpstreamName: "search"},
	}
	if _, denial := deps.Credits.Hold(ccTooBig, 100_000); denial == nil || denial.HTTPStatus != http.StatusPaymentRequired {
		t.Fatalf("expected 402 insufficient credits denial, got %+v", denial)
	}
}

func TestRedTeamF6_KeyLimitsAtomicConcurrentHoldAndSettlementIdempotency(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.MCP.Enabled = true
	keyStore := auth.NewKeyStore(cfg.Auth)
	apiKey, _ := keyStore.Create("scoped-f6", "user-1", nil, nil, map[string]string{
		"org_id":              "org-f6-atomic",
		ks.MetaBudgetLimitUSD: "0.01", // 10,000 micros total
		ks.MetaBudgetPeriod:   ks.PeriodDaily,
	})
	keySpend := ks.NewSpend(nil)
	holder := &mcpKeyLimitsHolder{
		keys:     keyStore,
		spend:    keySpend,
		inFlight: make(map[string]int64),
	}

	// Fire 8 concurrent holds of 6,000 micros ($0.006) against a $0.01 budget.
	// Only 1 hold may succeed; the other 7 must fail closed immediately.
	const workers = 8
	var admitted atomic.Int32
	var holds [workers]mcp.BudgetHold
	var wg sync.WaitGroup
	wg.Add(workers)
	for i := 0; i < workers; i++ {
		go func(idx int) {
			defer wg.Done()
			cc := &mcp.CallContext{
				RequestID:  "req-conc",
				ToolCallID: "tc-conc",
				Principal:  mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-f6-atomic", KeyID: apiKey.ID},
			}
			h, d := holder.Hold(cc, 6_000)
			if d == nil && h != nil {
				admitted.Add(1)
				holds[idx] = h
			}
		}(i)
	}
	wg.Wait()
	if got := admitted.Load(); got != 1 {
		t.Fatalf("concurrent atomic key-limit holds admitted %d, want exactly 1", got)
	}
	for _, h := range holds {
		if h != nil {
			h.Settle(6_000)
		}
	}
	// After settling 6,000 micros, a second 6,000-micro hold must still be denied (6000+6000 > 10000).
	ccAfter := &mcp.CallContext{
		Principal: mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-f6-atomic", KeyID: apiKey.ID},
	}
	if _, d := holder.Hold(ccAfter, 6_000); d == nil {
		t.Fatalf("expected denial after 6000/10000 micros spent")
	}
	// A smaller 4,000-micro hold fits inside the remaining budget.
	if h, d := holder.Hold(ccAfter, 4_000); d != nil || h == nil {
		t.Fatalf("expected 4000-micro hold to fit remaining budget, got denial=%+v", d)
	} else {
		h.Void()
	}

	// Verify tool Settlement records carry non-empty IdempotencyKey (holdID).
	memLedger := billing.NewMemoryLedger()
	orgLedger := creditsplugin.NewOrgLedger(memLedger)
	orgLedger.SetMicros("org-f6-idem", 50_000)
	ch := &mcpOrgCreditsHolder{ledger: orgLedger, holdTTL: defaultMCPCreditHoldTTL}
	cc := &mcp.CallContext{
		RequestID:  "req-idem-1",
		ToolCallID: "tc-idem-1",
		Principal:  mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-f6-idem", KeyID: "key-1"},
		Upstream:   mcp.UpstreamRef{ServerID: "fagi.exa", Managed: true},
		Tool:       mcp.ToolRef{UpstreamName: "search"},
		Billing:    mcp.CallBilling{UpstreamMicros: 5000, BilledMicros: 6000, MarkupMicros: 1000, MarkupBps: 2000},
	}
	hold, d := ch.Hold(cc, 6000)
	if d != nil {
		t.Fatalf("unexpected hold denial: %+v", d)
	}
	hold.Settle(6000)
	recs := memLedger.Outbox("org-f6-idem")
	if len(recs) == 0 || recs[len(recs)-1]["idempotency_key"] != "tc-idem-1" {
		t.Fatalf("expected tool settlement idempotency_key=%q, got %+v", "tc-idem-1", recs)
	}
}

type failingSettleVoidLedger struct {
	billing.Ledger
	settleErr error
	voidErr   error
}

func (l *failingSettleVoidLedger) Settle(ctx context.Context, org, holdID string, rec billing.Settlement) (billing.SettleResult, error) {
	if l.settleErr != nil {
		return billing.SettleResult{}, l.settleErr
	}
	return l.Ledger.Settle(ctx, org, holdID, rec)
}

func (l *failingSettleVoidLedger) Void(ctx context.Context, org, holdID string, rec billing.Settlement) (billing.SettleResult, error) {
	if l.voidErr != nil {
		return billing.SettleResult{}, l.voidErr
	}
	return l.Ledger.Void(ctx, org, holdID, rec)
}

func TestMCPOrgCreditHoldLogsSettleAndVoidErrors(t *testing.T) {
	var buf bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, &slog.HandlerOptions{Level: slog.LevelError})))
	t.Cleanup(func() { slog.SetDefault(prev) })

	base := billing.NewMemoryLedger()
	failing := &failingSettleVoidLedger{
		Ledger:    base,
		settleErr: errors.New("ledger settle write failed"),
		voidErr:   errors.New("ledger void write failed"),
	}
	orgLedger := creditsplugin.NewOrgLedger(failing)
	orgLedger.SetMicros("org-err-obs", 100_000)

	holder := &mcpOrgCreditsHolder{ledger: orgLedger, holdTTL: defaultMCPCreditHoldTTL}

	settleCC := &mcp.CallContext{
		RequestID:  "req-settle-err",
		ToolCallID: "hold-settle-err",
		Principal:  mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-err-obs", KeyID: "key-1"},
		Upstream:   mcp.UpstreamRef{ServerID: "fagi.exa", Managed: true},
		Tool:       mcp.ToolRef{UpstreamName: "search"},
		Billing:    mcp.CallBilling{UpstreamMicros: 4000, BilledMicros: 5000, MarkupMicros: 1000, MarkupBps: 2500},
	}
	settleHold, denial := holder.Hold(settleCC, 5000)
	if denial != nil || settleHold == nil {
		t.Fatalf("unexpected settle hold denial: %+v", denial)
	}
	settleHold.Settle(5000)

	voidCC := &mcp.CallContext{
		RequestID:  "req-void-err",
		ToolCallID: "hold-void-err",
		Principal:  mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-err-obs", KeyID: "key-1"},
		Upstream:   mcp.UpstreamRef{ServerID: "fagi.exa", Managed: true},
		Tool:       mcp.ToolRef{UpstreamName: "search"},
		Billing:    mcp.CallBilling{UpstreamMicros: 4000, BilledMicros: 5000, MarkupMicros: 1000, MarkupBps: 2500},
	}
	voidHold, denial := holder.Hold(voidCC, 5000)
	if denial != nil || voidHold == nil {
		t.Fatalf("unexpected void hold denial: %+v", denial)
	}
	voidHold.Void()

	logged := buf.String()
	for _, want := range []string{
		"mcp: failed to settle credit hold",
		"hold-settle-err",
		"req-settle-err",
		"ledger settle write failed",
		"mcp: failed to void credit hold",
		"hold-void-err",
		"req-void-err",
		"ledger void write failed",
	} {
		if !strings.Contains(logged, want) {
			t.Errorf("expected structured error log to contain %q, got:\n%s", want, logged)
		}
	}
}

type capturingLedger struct {
	*billing.MemoryLedger
	mu      sync.Mutex
	records []billing.Settlement
}

func (c *capturingLedger) Settle(ctx context.Context, orgID, requestID string, rec billing.Settlement) (billing.SettleResult, error) {
	c.mu.Lock()
	c.records = append(c.records, rec)
	c.mu.Unlock()
	return c.MemoryLedger.Settle(ctx, orgID, requestID, rec)
}

func (c *capturingLedger) Void(ctx context.Context, orgID, requestID string, rec billing.Settlement) (billing.SettleResult, error) {
	c.mu.Lock()
	c.records = append(c.records, rec)
	c.mu.Unlock()
	return c.MemoryLedger.Void(ctx, orgID, requestID, rec)
}

func TestMCPBillingSettlementRecordsMatchManagedSettlementV2Schema(t *testing.T) {
	capLedger := &capturingLedger{MemoryLedger: billing.NewMemoryLedger()}
	orgLedger := creditsplugin.NewOrgLedger(capLedger)
	orgLedger.SetMicros("org-schema-v2", 100_000)

	holder := &mcpOrgCreditsHolder{ledger: orgLedger}

	spendCC := &mcp.CallContext{
		RequestID:  "req-mcp-spend",
		ToolCallID: "tc-mcp-spend",
		Principal:  mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-schema-v2", KeyID: "key-1"},
		Upstream:   mcp.UpstreamRef{ServerID: "fagi.exa", Managed: true},
		Tool:       mcp.ToolRef{ExposedName: "exa__search", UpstreamName: "search"},
		Billing:    mcp.CallBilling{UpstreamMicros: 5000, BilledMicros: 5000, MarkupMicros: 0, MarkupBps: 0, CostSource: "price_card"},
	}
	spendHold, denial := holder.Hold(spendCC, 5000)
	if denial != nil || spendHold == nil {
		t.Fatalf("unexpected spend hold denial: %+v", denial)
	}
	spendHold.Settle(5000)

	voidCC := &mcp.CallContext{
		RequestID:  "req-mcp-void",
		ToolCallID: "tc-mcp-void",
		Principal:  mcp.Principal{Kind: mcp.PrincipalKey, OrgID: "org-schema-v2", KeyID: "key-1"},
		Upstream:   mcp.UpstreamRef{ServerID: "fagi.exa", Managed: true},
		Tool:       mcp.ToolRef{ExposedName: "exa__search", UpstreamName: "search"},
		Billing:    mcp.CallBilling{UpstreamMicros: 5000, BilledMicros: 5000, MarkupMicros: 0, MarkupBps: 0, CostSource: "price_card"},
	}
	voidHold, denial := holder.Hold(voidCC, 5000)
	if denial != nil || voidHold == nil {
		t.Fatalf("unexpected void hold denial: %+v", denial)
	}
	voidHold.Void()

	if len(capLedger.records) != 2 {
		t.Fatalf("expected 2 settlement records (spend + void), got %d", len(capLedger.records))
	}

	rawSchema, err := os.ReadFile(filepath.Join("..", "..", "..", "api_contracts", "gateway", "examples", "managed-settlement-v2.schema.json"))
	if err != nil {
		t.Fatalf("read managed-settlement-v2.schema.json: %v", err)
	}
	var schema struct {
		Required   []string `json:"required"`
		Properties map[string]struct {
			Enum []string `json:"enum"`
		} `json:"properties"`
	}
	if err := json.Unmarshal(rawSchema, &schema); err != nil {
		t.Fatalf("parse managed-settlement-v2.schema.json: %v", err)
	}
	validateV2 := func(label string, fields map[string]string) {
		t.Helper()
		for _, req := range schema.Required {
			if _, ok := fields[req]; !ok {
				t.Fatalf("%s missing required managed-settlement-v2 field %q", label, req)
			}
		}
		for k, v := range fields {
			prop, ok := schema.Properties[k]
			if !ok {
				t.Fatalf("%s emitted undeclared managed-settlement-v2 field %q", label, k)
			}
			if len(prop.Enum) > 0 && !slices.Contains(prop.Enum, v) {
				t.Fatalf("%s field %q = %q, want one of %v", label, k, v, prop.Enum)
			}
		}
	}

	spendFields := capLedger.records[0].FieldMap()
	if spendFields["v"] != "2" || spendFields["cost_source"] != "price_card" || spendFields["charge_state"] != "priced" || spendFields["product"] != "tool" {
		t.Fatalf("unexpected spend fields: %+v", spendFields)
	}
	validateV2("spend", spendFields)

	rawV1Schema, err := os.ReadFile(filepath.Join("..", "..", "..", "api_contracts", "gateway", "examples", "managed-settlement-v1.schema.json"))
	if err != nil {
		t.Fatalf("read managed-settlement-v1.schema.json: %v", err)
	}
	var v1Schema struct {
		Required   []string `json:"required"`
		Properties map[string]struct {
			Enum []string `json:"enum"`
		} `json:"properties"`
	}
	if err := json.Unmarshal(rawV1Schema, &v1Schema); err != nil {
		t.Fatalf("parse managed-settlement-v1.schema.json: %v", err)
	}

	voidFields := capLedger.records[1].FieldMap()
	if voidFields["v"] != "1" || voidFields["cost_source"] != "price_card" || voidFields["kind"] != "void" {
		t.Fatalf("unexpected void fields: %+v", voidFields)
	}
	if _, hasProduct := voidFields["product"]; hasProduct {
		t.Fatalf("void record must not emit product field: %+v", voidFields)
	}
	for _, req := range v1Schema.Required {
		if _, ok := voidFields[req]; !ok {
			t.Fatalf("void missing required managed-settlement-v1 field %q", req)
		}
	}
	for k, v := range voidFields {
		prop, ok := v1Schema.Properties[k]
		if !ok {
			t.Fatalf("void emitted undeclared managed-settlement-v1 field %q", k)
		}
		if len(prop.Enum) > 0 && !slices.Contains(prop.Enum, v) {
			t.Fatalf("void field %q = %q, want one of %v", k, v, prop.Enum)
		}
	}
}
