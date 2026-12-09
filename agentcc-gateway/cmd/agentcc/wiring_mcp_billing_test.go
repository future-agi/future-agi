package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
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

	priceServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/agentcc/internal/mcp/tool-price-cards/" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		if r.Header.Get("X-Agentcc-MCP-Internal") != "test-price-secret" {
			w.WriteHeader(http.StatusUnauthorized)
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

	cfg := config.DefaultConfig()
	cfg.MCP.Enabled = true
	cfg.MCP.StateKeys = []string{mcpTestStateKey}
	cfg.MCP.Django.BaseURL = priceServer.URL
	cfg.MCP.Django.InternalTokenSecret = "test-price-secret"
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
