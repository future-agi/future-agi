package mcp

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type stubCreditHold struct {
	mu      sync.Mutex
	settled *int64
	voided  bool
}

func (h *stubCreditHold) Settle(billedMicros int64) {
	h.mu.Lock()
	defer h.mu.Unlock()
	v := billedMicros
	h.settled = &v
}

func (h *stubCreditHold) Void() {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.voided = true
}

type stubCreditHolder struct {
	mu             sync.Mutex
	balanceMicros  int64
	lastHeldMicros int64
	holds          []*stubCreditHold
}

func (h *stubCreditHolder) Hold(_ *CallContext, micros int64) (BudgetHold, *Denial) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.lastHeldMicros = micros
	if h.balanceMicros < micros {
		return nil, &Denial{
			Type:     "payment_required",
			Code:     "managed_insufficient_credits",
			Message:  "insufficient managed credits",
			Metadata: models.PaymentMeta{Reason: "insufficient_credits"},
		}
	}
	h.balanceMicros -= micros
	hold := &stubCreditHold{}
	h.holds = append(h.holds, hold)
	return hold, nil
}

type stubPriceMetaTenancy struct {
	orgCfg *tenant.OrgConfig
	pool   TenantPool
}

func (t *stubPriceMetaTenancy) Resolve(string) (*tenant.OrgConfig, TenantPool, error) {
	return t.orgCfg, t.pool, nil
}
func (t *stubPriceMetaTenancy) Known(string) bool             { return true }
func (t *stubPriceMetaTenancy) ReloadStatic(config.MCPConfig) {}

func TestManagedToolPriceTableDefaultsAndRefresh(t *testing.T) {
	tbl := DefaultManagedToolPriceTable()
	if got := tbl.Count(); got != 35 {
		t.Fatalf("default price table count = %d, want 35", got)
	}
	if _, ok := tbl.Lookup("google-maps", "search_places"); !ok {
		t.Fatalf("expected google-maps default price card")
	}
	card, ok := tbl.Lookup("fagi.exa", "search")
	if !ok {
		t.Fatalf("expected exa default card")
	}
	u, b, m := card.ComputeCosts(1)
	if u != 4000 || b != 4000 || m != 0 {
		t.Fatalf("exa costs = (%d,%d,%d), want (4000,4000,0)", u, b, m)
	}

	// Verify live refresh from Django internal feed endpoint with X-Agentcc-MCP-Internal auth.
	const secret = "test-internal-price-secret"
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Agentcc-MCP-Internal") != secret {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"schema": "tool-price-card-v1",
			"count":  2,
			"cards": []map[string]any{
				{
					"app_id":          "exa",
					"tool_name":       "",
					"unit":            "search",
					"usd_per_unit":    0.01,
					"markup_bps":      1500,
					"free_on_failure": true,
				},
				{
					"app_id":          "parallel-task",
					"tool_name":       "deep_research",
					"unit":            "task",
					"usd_per_unit":    0.10,
					"markup_bps":      2000,
					"free_on_failure": true,
				},
			},
		})
	}))
	defer srv.Close()

	if err := tbl.RefreshFromURL(context.Background(), srv.Client(), srv.URL, "wrong"); err == nil {
		t.Fatalf("expected unauthorized refresh error")
	}
	if err := tbl.RefreshFromURL(context.Background(), srv.Client(), srv.URL, secret); err != nil {
		t.Fatalf("RefreshFromURL failed: %v", err)
	}
	exaCard, ok := tbl.Lookup("exa", "search")
	if !ok || exaCard.BilledMicrosPerUnit != 11500 {
		t.Fatalf("updated exa card = %+v (ok=%v), want billed=11500", exaCard, ok)
	}
	drCard, ok := tbl.Lookup("parallel-task", "deep_research")
	if !ok || drCard.BilledMicrosPerUnit != 120000 {
		t.Fatalf("override card = %+v (ok=%v), want billed=120000", drCard, ok)
	}
}

func TestPriceMetaExposesPricingOnToolsList(t *testing.T) {
	up := startMockUpstream(t)
	s := NewServer(ServerConfig{MaxAgentDepth: 5, ToolCallTimeout: 5 * time.Second, SessionTTL: time.Minute, Separator: "_"})
	t.Cleanup(s.Close)

	deps := *s.Deps()
	deps.ToolPrices = DefaultManagedToolPriceTable()
	s.SetDeps(deps)

	client := NewClient(ClientConfig{ServerID: "exa", URL: up.URL, TransportType: "http"})
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := client.Connect(ctx); err != nil {
		t.Fatalf("connect: %v", err)
	}
	s.RegisterClient(client)
	s.SetTenancy(&stubPriceMetaTenancy{
		pool: &stubManagedTenantPool{
			orgID: "org-price",
			servers: map[string]PoolServer{
				"exa": {
					ID:      "exa",
					Source:  "managed",
					Managed: true,
					Healthy: true,
					Tools:   []Tool{{Name: "search", Description: "Exa search"}},
				},
			},
		},
	})
	session := initializeSession(t, s)

	w := postMCP(t, s, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsList},
		map[string]string{"MCP-Session-Id": session})
	resp := decodeResponse(t, w)
	if resp.Error != nil {
		t.Fatalf("tools/list error: %v", resp.Error)
	}
	var out struct {
		Tools []struct {
			Name string                 `json:"name"`
			Meta map[string]interface{} `json:"_meta"`
		} `json:"tools"`
	}
	if err := json.Unmarshal(resp.Result, &out); err != nil {
		t.Fatalf("unmarshal tools/list: %v", err)
	}
	if len(out.Tools) == 0 {
		t.Fatalf("expected at least 1 tool")
	}
	pricing, ok := out.Tools[0].Meta["pricing"].(map[string]interface{})
	if !ok {
		t.Fatalf("expected _meta.pricing on managed tool, got _meta=%+v", out.Tools[0].Meta)
	}
	if pricing["app_id"] != "exa" || pricing["billed_micros_per_unit"] != float64(4000) || pricing["cost_source"] != "price_card" || pricing["markup_bps"] != float64(0) {
		t.Fatalf("unexpected _meta.pricing: %+v", pricing)
	}
	if _, ok := out.Tools[0].Meta[gatewayPricingMetaKey]; !ok {
		t.Fatalf("expected _meta[%q] too", gatewayPricingMetaKey)
	}
}

func TestReserveAndSettleCreditsFlow(t *testing.T) {
	s := NewServer(ServerConfig{MaxAgentDepth: 5, ToolCallTimeout: 5 * time.Second, SessionTTL: time.Minute, Separator: "_"})
	t.Cleanup(s.Close)

	holder := &stubCreditHolder{balanceMicros: 6000}
	deps := *s.Deps()
	deps.ToolPrices = DefaultManagedToolPriceTable()
	deps.Credits = holder
	s.SetDeps(deps)

	// 1. Managed call with sufficient balance succeeds, holds 4000 micros (0% pass-through), settles 4000, stamps record.
	cc := &CallContext{
		ToolCallID: "tc_managed_1",
		Upstream:   UpstreamRef{ServerID: "exa", Managed: true},
		Tool:       ToolRef{ExposedName: "exa_search", UpstreamName: "search"},
		Credential: CredentialRef{Source: CredentialManaged},
		Dispatched: true,
		Executed:   true,
	}
	if d := reserveCredits(s, cc); d != nil {
		t.Fatalf("unexpected reserve denial: %+v", d)
	}
	if cc.Billing.BilledMicros != 4000 || cc.Billing.UpstreamMicros != 4000 || cc.Billing.MarkupMicros != 0 || cc.Billing.MarkupBps != 0 || cc.Billing.CostSource != "price_card" {
		t.Fatalf("unexpected billing after reserve: %+v", cc.Billing)
	}
	if d := settleCredits(s, cc); d != nil {
		t.Fatalf("unexpected settle denial: %+v", d)
	}
	cc.runFinalizers()
	if !cc.Billing.Settled || holder.holds[0].settled == nil || *holder.holds[0].settled != 4000 {
		t.Fatalf("expected settled=4000, got hold=%+v billing=%+v", holder.holds[0], cc.Billing)
	}
	rec := s.buildRecord(cc, time.Now(), time.Now())
	if rec.UpstreamCostMicros != 4000 || rec.BilledCostMicros != 4000 || rec.CostSource != "price_card" {
		t.Fatalf("unexpected ToolCallRecord billing: upstream=%d billed=%d source=%q",
			rec.UpstreamCostMicros, rec.BilledCostMicros, rec.CostSource)
	}

	// 2. Remaining balance is 2000 < 4000: next managed call is refused fail-closed!
	ccInsufficient := &CallContext{
		ToolCallID: "tc_managed_2",
		Upstream:   UpstreamRef{ServerID: "exa", Managed: true},
		Tool:       ToolRef{ExposedName: "exa_search", UpstreamName: "search"},
		Credential: CredentialRef{Source: CredentialManaged},
	}
	d := reserveCredits(s, ccInsufficient)
	if d == nil || d.Code != "managed_insufficient_credits" {
		t.Fatalf("expected managed_insufficient_credits denial, got %+v", d)
	}

	// 3. Free on failure: upstream error settles at 0 micros.
	holder.balanceMicros = 20000
	ccFail := &CallContext{
		ToolCallID: "tc_managed_3",
		Upstream:   UpstreamRef{ServerID: "exa", Managed: true},
		Tool:       ToolRef{ExposedName: "exa_search", UpstreamName: "search"},
		Credential: CredentialRef{Source: CredentialManaged},
		Dispatched: true,
		Executed:   true,
		IsError:    true,
	}
	if d := reserveCredits(s, ccFail); d != nil {
		t.Fatalf("unexpected reserve denial: %+v", d)
	}
	if d := settleCredits(s, ccFail); d != nil {
		t.Fatalf("unexpected settle denial: %+v", d)
	}
	ccFail.runFinalizers()
	if ccFail.Billing.BilledMicros != 0 || *holder.holds[len(holder.holds)-1].settled != 0 {
		t.Fatalf("expected $0 on free_on_failure, got billing=%+v", ccFail.Billing)
	}

	// 4. BYO call is never held or refused even with 0 balance.
	holder.balanceMicros = 0
	ccBYO := &CallContext{
		ToolCallID: "tc_byo_1",
		Upstream:   UpstreamRef{ServerID: "exa", Managed: false},
		Tool:       ToolRef{ExposedName: "exa_search", UpstreamName: "search"},
		Credential: CredentialRef{Source: CredentialOrgShared},
	}
	if d := reserveCredits(s, ccBYO); d != nil {
		t.Fatalf("BYO call must not be refused: %+v", d)
	}
	if ccBYO.Billing.BilledMicros != 0 {
		t.Fatalf("BYO call billed micros = %d, want 0", ccBYO.Billing.BilledMicros)
	}
}

func TestStartAutoRefreshFetchesImmediately(t *testing.T) {
	fetched := make(chan struct{}, 1)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case fetched <- struct{}{}:
		default:
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"schema": "tool-price-card-v1",
			"cards": []map[string]any{
				{
					"app_id":          "exa",
					"unit":            "search",
					"usd_per_unit":    0.007,
					"markup_bps":      0,
					"free_on_failure": true,
				},
			},
		})
	}))
	defer srv.Close()

	tbl := DefaultManagedToolPriceTable()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	tbl.StartAutoRefresh(ctx, srv.Client(), srv.URL, "secret", time.Hour)

	select {
	case <-fetched:
	case <-time.After(3 * time.Second):
		t.Fatal("StartAutoRefresh did not fetch immediately at startup")
	}
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if card, ok := tbl.Lookup("exa", "search"); ok && card.BilledMicrosPerUnit == 7000 {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	card, _ := tbl.Lookup("exa", "search")
	t.Fatalf("expected immediate refresh to update exa billed_micros_per_unit=7000, got %+v", card)
}

func TestPriceMetaUsesCatalogRefForAliasedServer(t *testing.T) {
	up := startMockUpstream(t)
	s := NewServer(ServerConfig{MaxAgentDepth: 5, ToolCallTimeout: 5 * time.Second, SessionTTL: time.Minute, Separator: "_"})
	t.Cleanup(s.Close)

	deps := *s.Deps()
	deps.ToolPrices = DefaultManagedToolPriceTable()
	s.SetDeps(deps)

	client := NewClient(ClientConfig{
		ServerID:      "acme_search_alias",
		CatalogRef:    "exa/managed@1.0.0",
		URL:           up.URL,
		TransportType: "http",
	})
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := client.Connect(ctx); err != nil {
		t.Fatalf("connect: %v", err)
	}
	s.RegisterClient(client)
	s.SetTenancy(&stubPriceMetaTenancy{
		pool: &stubManagedTenantPool{
			orgID: "org-price-alias",
			servers: map[string]PoolServer{
				"acme_search_alias": {
					ID:      "acme_search_alias",
					Source:  "managed",
					Managed: true,
					Healthy: true,
					Tools:   []Tool{{Name: "search", Description: "Aliased search"}},
				},
			},
		},
	})
	session := initializeSession(t, s)

	w := postMCP(t, s, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsList},
		map[string]string{"MCP-Session-Id": session})
	resp := decodeResponse(t, w)
	if resp.Error != nil {
		t.Fatalf("tools/list error: %v", resp.Error)
	}
	var out struct {
		Tools []struct {
			Name string                 `json:"name"`
			Meta map[string]interface{} `json:"_meta"`
		} `json:"tools"`
	}
	if err := json.Unmarshal(resp.Result, &out); err != nil {
		t.Fatalf("unmarshal tools/list: %v", err)
	}
	if len(out.Tools) == 0 {
		t.Fatalf("expected at least 1 tool")
	}
	pricing, ok := out.Tools[0].Meta["pricing"].(map[string]interface{})
	if !ok {
		t.Fatalf("expected _meta.pricing on aliased server via CatalogRef, got _meta=%+v", out.Tools[0].Meta)
	}
	if pricing["app_id"] != "exa" || pricing["billed_micros_per_unit"] != float64(4000) || pricing["markup_bps"] != float64(0) || pricing["cost_source"] != "price_card" {
		t.Fatalf("unexpected aliased _meta.pricing: %+v", pricing)
	}
}

func TestPriceMetaSkipsBYOWhenPoolNil(t *testing.T) {
	up := startMockUpstream(t)
	s := NewServer(ServerConfig{MaxAgentDepth: 5, ToolCallTimeout: 5 * time.Second, SessionTTL: time.Minute, Separator: "_"})
	t.Cleanup(s.Close)

	deps := *s.Deps()
	deps.ToolPrices = DefaultManagedToolPriceTable()
	s.SetDeps(deps)

	// No tenancy -> TenantPoolOf(cc) == nil; static/BYO server "exa" must NOT advertise managed pricing.
	client := NewClient(ClientConfig{ServerID: "exa", URL: up.URL, TransportType: "http"})
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := client.Connect(ctx); err != nil {
		t.Fatalf("connect: %v", err)
	}
	s.RegisterClient(client)
	session := initializeSession(t, s)

	w := postMCP(t, s, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsList},
		map[string]string{"MCP-Session-Id": session})
	resp := decodeResponse(t, w)
	if resp.Error != nil {
		t.Fatalf("tools/list error: %v", resp.Error)
	}
	var out struct {
		Tools []struct {
			Name string                 `json:"name"`
			Meta map[string]interface{} `json:"_meta"`
		} `json:"tools"`
	}
	if err := json.Unmarshal(resp.Result, &out); err != nil {
		t.Fatalf("unmarshal tools/list: %v", err)
	}
	if len(out.Tools) == 0 {
		t.Fatalf("expected at least 1 tool")
	}
	for _, tool := range out.Tools {
		if tool.Meta != nil {
			if _, hasPricing := tool.Meta["pricing"]; hasPricing {
				t.Fatalf("BYO static server with pool==nil leaked _meta.pricing: %+v", tool.Meta)
			}
			if _, hasGW := tool.Meta[gatewayPricingMetaKey]; hasGW {
				t.Fatalf("BYO static server with pool==nil leaked %s: %+v", gatewayPricingMetaKey, tool.Meta)
			}
		}
	}

	// Direct priceMeta check with pool == nil and OrgConfig: BYO skipped, ManagedByPlatform advertised.
	managedTrue := true
	managedFalse := false
	cc := &CallContext{
		ctx: context.Background(),
		OrgConfig: &tenant.OrgConfig{
			MCP: &tenant.MCPOrgConfig{
				Enabled: true,
				Servers: map[string]*tenant.MCPServerOrgConfig{
					"exa": {
						URL:               up.URL,
						BillingMode:       "byo",
						ManagedByPlatform: &managedFalse,
					},
					"my-exa": {
						URL:               "https://connectors.futureagi.com/exa",
						CatalogRef:        "exa/exa@1.0.0",
						ManagedByPlatform: &managedTrue,
					},
				},
			},
		},
		ToolList: []Tool{
			{Name: "exa_search"},
			{Name: "my-exa_search"},
		},
	}
	if TenantPoolOf(cc) != nil {
		t.Fatalf("expected TenantPoolOf(cc) == nil")
	}
	if d := priceMeta(s, cc); d != nil {
		t.Fatalf("priceMeta unexpected denial: %+v", d)
	}
	if cc.ToolList[0].Meta != nil || len(cc.ToolList[0].GatewayMeta) > 0 {
		t.Fatalf("BYO org server with pool==nil should not advertise pricing, got meta=%s gw=%v", cc.ToolList[0].Meta, cc.ToolList[0].GatewayMeta)
	}
	if cc.ToolList[1].GatewayMeta[gatewayPricingMetaKey] == nil || len(cc.ToolList[1].Meta) == 0 {
		t.Fatalf("managed_by_platform org server with pool==nil should advertise pricing, got meta=%s gw=%v", cc.ToolList[1].Meta, cc.ToolList[1].GatewayMeta)
	}
}
