package mcp

import (
	"context"
	"encoding/json"
	"math"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"
)

func TestManagedToolPriceTableRefreshFromURLKeepsVendorPricingURL(t *testing.T) {
	const wantSecret = "mcp-django-internal-secret-for-test-0123456789"
	var gotHeader string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotHeader = r.Header.Get("X-Agentcc-MCP-Internal")
		if gotHeader != wantSecret {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"schema":             "tool-price-card-v1",
			"schema_version":     "managed-tool-price-cards/v1",
			"count":              1,
			"default_markup_bps": 0,
			"cards": []map[string]any{
				{
					"app_id":                   "exa",
					"unit":                     "search",
					"usd_per_unit":             0.004,
					"upstream_usd_per_unit":    0.004,
					"upstream_micros_per_unit": 4000,
					"billed_micros_per_unit":   4000,
					"markup_bps":               0,
					"free_on_failure":          true,
					"last_verified_at":         "2026-12-14",
					"vendor_pricing_url":       "https://exa.ai/pricing",
					"source_url":               "https://exa.ai/pricing",
				},
			},
		})
	}))
	defer srv.Close()

	table := NewManagedToolPriceTable()
	if err := table.RefreshFromURL(context.Background(), srv.Client(), srv.URL, "wrong-secret"); err == nil {
		t.Fatal("expected RefreshFromURL with wrong secret to fail")
	}
	if err := table.RefreshFromURL(context.Background(), srv.Client(), srv.URL, wantSecret); err != nil {
		t.Fatalf("RefreshFromURL failed: %v", err)
	}
	if gotHeader != wantSecret {
		t.Fatalf("X-Agentcc-MCP-Internal = %q, want %q", gotHeader, wantSecret)
	}
	card, ok := table.Lookup("exa", "search")
	if !ok {
		t.Fatal("expected exa card after RefreshFromURL")
	}
	if card.VendorPricingURL != "https://exa.ai/pricing" {
		t.Fatalf("VendorPricingURL = %q, want https://exa.ai/pricing", card.VendorPricingURL)
	}
	if card.MarkupBps != 0 {
		t.Fatalf("MarkupBps = %d, want 0", card.MarkupBps)
	}
	upstream, billed, markup := card.ComputeCosts(1)
	if upstream != 4000 || billed != 4000 || markup != 0 {
		t.Fatalf("ComputeCosts(1) = (%d, %d, %d), want (4000, 4000, 0)", upstream, billed, markup)
	}
}

func TestBuildMCPCallUsageEventBYOAndManaged(t *testing.T) {
	now := time.Date(2026, 12, 17, 6, 0, 0, 0, time.UTC)

	byoCC := &CallContext{
		ToolCallID: "tc_byo_1",
		RequestID:  "req_byo_1",
		Principal:  Principal{OrgID: "org-1"},
		Dispatched: true,
		Executed:   true,
	}
	byoCC.Upstream.ServerID = "custom-byo"
	byoCC.Tool.ExposedName = "custom-byo__query"
	byoCC.Tool.UpstreamName = "query"
	byoRec := ToolCallRecord{
		ToolCallID:   "tc_byo_1",
		OrgID:        "org-1",
		RequestID:    "req_byo_1",
		ServerID:     "custom-byo",
		UpstreamTool: "query",
		BillingMode:  BillingBYOK,
		Outcome:      "ok",
		Dispatched:   true,
	}
	byoEv := buildMCPCallUsageEvent(byoCC, byoRec, now)
	if byoEv.Dimension != "mcp_byo_calls" || byoEv.ConnectorClass != "byo" || byoEv.Calls != 1 || byoEv.UpstreamUSD != 0 {
		t.Fatalf("unexpected BYO usage event: %+v", byoEv)
	}

	managedCC := &CallContext{
		ToolCallID: "tc_exa_1",
		RequestID:  "req_exa_1",
		Principal:  Principal{OrgID: "org-1"},
		Dispatched: true,
		Executed:   true,
	}
	managedCC.Upstream.ServerID = "exa"
	managedCC.Upstream.Managed = true
	managedCC.Tool.ExposedName = "exa__search"
	managedCC.Tool.UpstreamName = "search"
	managedCC.Billing.Mode = BillingManaged
	managedCC.Billing.CredentialType = BillingManaged
	managedCC.Billing.UpstreamMicros = 4000
	managedCC.Billing.BilledMicros = 4000
	managedCC.Billing.MarkupBps = 0
	managedRec := ToolCallRecord{
		ToolCallID:         "tc_exa_1",
		OrgID:              "org-1",
		RequestID:          "req_exa_1",
		ServerID:           "exa",
		UpstreamTool:       "search",
		BillingMode:        BillingManaged,
		CredentialType:     BillingManaged,
		UpstreamCostMicros: 4000,
		BilledCostMicros:   4000,
		MarkupBps:          0,
		Outcome:            "ok",
		Dispatched:         true,
	}
	managedEv := buildMCPCallUsageEvent(managedCC, managedRec, now)
	if managedEv.Dimension != "mcp_managed_calls" || managedEv.ConnectorClass != "managed" || managedEv.Calls != 1 {
		t.Fatalf("unexpected managed usage event: %+v", managedEv)
	}
	if math.Abs(managedEv.UpstreamUSD-0.004) > 1e-9 || managedEv.UpstreamCostMicros != 4000 || managedEv.BilledCostMicros != 4000 || managedEv.MarkupBps != 0 {
		t.Fatalf("unexpected managed pricing fields: %+v", managedEv)
	}
}

func TestRecordCellEmitEmitsMCPCallUsageEventWhenWired(t *testing.T) {
	srv := NewServer(ServerConfig{})
	var mu sync.Mutex
	var kinds []string
	var usageEvs []MCPCallUsageEvent
	srv.SetDeps(Deps{
		Events: func(kind string, _ any) {
			mu.Lock()
			kinds = append(kinds, kind)
			mu.Unlock()
		},
		UsageEvents: func(kind string, payload any) {
			mu.Lock()
			kinds = append(kinds, kind)
			if ev, ok := payload.(MCPCallUsageEvent); ok {
				usageEvs = append(usageEvs, ev)
			}
			mu.Unlock()
		},
	})

	byo := &CallContext{
		ToolCallID: "tc_emit_byo",
		Principal:  Principal{OrgID: "org-test"},
		Dispatched: true,
		Executed:   true,
	}
	byo.Upstream.ServerID = "github"
	byo.Tool.ExposedName = "github__list_issues"
	byo.Tool.UpstreamName = "list_issues"
	if d := registerRecord(srv, byo); d != nil {
		t.Fatalf("registerRecord: %v", d)
	}
	if d := reserveCredits(srv, byo); d != nil {
		t.Fatalf("reserveCredits(byo): %v", d)
	}
	byo.runFinalizers()

	managed := &CallContext{
		ToolCallID: "tc_emit_managed",
		Principal:  Principal{OrgID: "org-test"},
		Dispatched: true,
		Executed:   true,
	}
	managed.Upstream.ServerID = "exa"
	managed.Upstream.Managed = true
	managed.Tool.ExposedName = "exa__search"
	managed.Tool.UpstreamName = "search"
	managed.Billing.Mode = BillingManaged
	managed.Billing.CredentialType = BillingManaged
	managed.Billing.UpstreamMicros = 4000
	managed.Billing.BilledMicros = 4000
	managed.Billing.MarkupBps = 0
	if d := registerRecord(srv, managed); d != nil {
		t.Fatalf("registerRecord(managed): %v", d)
	}
	managed.runFinalizers()

	mu.Lock()
	defer mu.Unlock()
	if len(usageEvs) != 2 {
		t.Fatalf("got %d mcp_call usage events, want 2 (kinds=%v)", len(usageEvs), kinds)
	}
	if usageEvs[0].Dimension != "mcp_byo_calls" || usageEvs[0].ConnectorClass != "byo" || usageEvs[0].Calls != 1 {
		t.Fatalf("usageEvs[0] = %+v, want mcp_byo_calls", usageEvs[0])
	}
	if usageEvs[1].Dimension != "mcp_managed_calls" || usageEvs[1].ConnectorClass != "managed" || usageEvs[1].Calls != 1 || math.Abs(usageEvs[1].UpstreamUSD-0.004) > 1e-9 {
		t.Fatalf("usageEvs[1] = %+v, want mcp_managed_calls 0.004 USD", usageEvs[1])
	}
}
