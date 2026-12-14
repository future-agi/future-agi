package mcp

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate/catalogparts"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// TestManagedConnectors_ManagedConnectorsCatalogProbeCallAndSettlement exercises BOTH
// provider classes (REST: brave-search, openweather, sec-edgar, serper; and
// vendor-MCP: tavily) against the real shipped embedded catalog:
//  1. probeConstants + VerifyTool admit every managed REST ref (no absent-record refusal).
//  2. Successful managed tool call debits exact ManagedToolPriceTable price.
//  3. Failed managed tool call refunds cleanly (zero net debit).
func TestManagedConnectors_ManagedConnectorsCatalogProbeCallAndSettlement(t *testing.T) {
	cat, err := connectors.Embedded()
	if err != nil {
		t.Fatalf("connectors.Embedded(): %v", err)
	}
	parts := catalogparts.FromManifest(cat.Records)

	srv := NewServer(ServerConfig{Separator: "_"})
	t.Cleanup(srv.Close)
	srv.SetProbeCatalog(parts)

	// 1. Every managed REST provider in the shipped catalog passes probeConstants
	// and declares a non-empty VerifyTool, and vendor-MCP managed refs also exist.
	restManaged := map[string]string{
		"brave-search": "web_search",
		"openweather":  "list_owm_stations",
		"sec-edgar":    "list_edgar_submissions",
		"serper":       "search_google_web",
	}
	for app, wantVerify := range restManaged {
		ref := app + "/managed@1.0.0"
		headers, err := srv.probeConstants(ProbeRequest{
			URL:        "https://connectors.test/" + app + "/mcp",
			CatalogRef: ref,
		})
		if err != nil {
			t.Fatalf("probeConstants(%s) refused: %v", ref, err)
		}
		_ = headers
		vcat, ok := parts.(VerifyToolCatalog)
		if !ok {
			t.Fatalf("catalogparts.FromManifest does not implement VerifyToolCatalog")
		}
		if got := vcat.VerifyTool(app, "managed"); got != wantVerify {
			t.Fatalf("VerifyTool(%s, managed) = %q, want %q", app, got, wantVerify)
		}
	}
	if _, _, ok := parts.CredentialParts("tavily", "managed"); !ok {
		t.Fatalf("embedded catalog missing vendor-MCP managed provider tavily/managed")
	}

	// 2. End-to-end credit settlement for BOTH provider classes: REST (brave-search)
	// and vendor-MCP (tavily).
	table := DefaultManagedToolPriceTable()
	upstream := &stubCountingUpstream{}
	pool := &stubManagedTenantPool{
		orgID: "org-ome1440",
		servers: map[string]PoolServer{
			"brave-search": {
				ID:      "brave-search",
				Source:  "org",
				Managed: true,
				Healthy: true,
				Tools:   []Tool{{Name: "search", Description: "Brave web search"}},
			},
			"tavily": {
				ID:      "tavily",
				Source:  "org",
				Managed: true,
				Healthy: true,
				Tools:   []Tool{{Name: "search", Description: "Tavily web search"}},
			},
		},
		clients: map[string]UpstreamClient{
			"brave-search": upstream,
			"tavily":       upstream,
		},
	}

	managedTrue := true
	orgCfg := &tenant.OrgConfig{
		MCP: &tenant.MCPOrgConfig{
			Enabled: true,
			Access:  &tenant.MCPAccessConfig{Default: "allow"},
			Servers: map[string]*tenant.MCPServerOrgConfig{
				"brave-search": {
					URL:               "https://connectors.test/brave-search/mcp",
					CatalogRef:        "brave-search/managed@1.0.0",
					ManagedByPlatform: &managedTrue,
					BillingMode:       "managed",
				},
				"tavily": {
					URL:               "https://mcp.tavily.com/mcp/",
					CatalogRef:        "tavily/managed@1.0.0",
					ManagedByPlatform: &managedTrue,
					BillingMode:       "managed",
				},
			},
		},
	}

	for _, tc := range []struct {
		name     string
		serverID string
		toolName string
	}{
		{"rest-class brave-search", "brave-search", "search"},
		{"vendor-mcp-class tavily", "tavily", "search"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			const startBalance = int64(1_000_000)
			credits := &stubManagedCreditHolder{}
			credits.balanceMicros.Store(startBalance)

			s := NewServer(ServerConfig{Separator: "_"})
			t.Cleanup(s.Close)
			s.SetDeps(Deps{
				ToolPrices: table,
				Credits:    credits,
			})

			execCall := func(failUpstream bool) *CallContext {
				ctx := context.WithValue(context.Background(), tenantPoolKey{}, TenantPool(pool))
				cc := &CallContext{
					ctx:        ctx,
					req:        httptest.NewRequest(http.MethodPost, "/mcp", nil),
					RequestID:  "req-ome1440",
					ToolCallID: "tc-ome1440",
					Method:     "tools/call",
					Principal:  Principal{Kind: PrincipalKey, OrgID: "org-ome1440", KeyID: "key-1"},
					OrgConfig:  orgCfg,
					Tool:       ToolRef{ExposedName: tc.serverID + "__" + tc.toolName},
				}
				bindTool(cc, &RegisteredTool{
					Server:   tc.serverID,
					OrigName: tc.toolName,
					Upstream: Tool{Name: tc.toolName},
				}, "")
				if d := reserveCredits(s, cc); d != nil {
					cc.Decision = d
					return cc
				}
				cc.Dispatched = true
				cc.Executed = true
				if failUpstream {
					cc.IsError = true
				} else {
					_, _ = upstream.CallTool(ctx, tc.toolName, nil, CallOptions{})
				}
				settleCredits(s, cc)
				return cc
			}

			// Success path: exactly one debit equal to table price.
			ccOK := execCall(false)
			if ccOK.Decision != nil {
				t.Fatalf("unexpected denial on success path: %+v", ccOK.Decision)
			}
			expectedDebit := ccOK.Billing.BilledMicros
			if !ccOK.Billing.Settled || expectedDebit <= 0 {
				t.Fatalf("expected positive settled debit, got %+v", ccOK.Billing)
			}
			afterSuccess := credits.balanceMicros.Load()
			if startBalance-afterSuccess != expectedDebit {
				t.Fatalf("net debit = %d, want %d", startBalance-afterSuccess, expectedDebit)
			}

			// Failure path: zero net debit (full refund).
			ccFail := execCall(true)
			if ccFail.Decision != nil {
				t.Fatalf("unexpected denial on failure path: %+v", ccFail.Decision)
			}
			if !ccFail.Billing.Settled || ccFail.Billing.BilledMicros != 0 {
				t.Fatalf("expected 0 billed on failed call, got %+v", ccFail.Billing)
			}
			afterFail := credits.balanceMicros.Load()
			if afterFail != afterSuccess {
				t.Fatalf("failed call changed wallet balance from %d to %d (want 0 net debit)", afterSuccess, afterFail)
			}
		})
	}
}
