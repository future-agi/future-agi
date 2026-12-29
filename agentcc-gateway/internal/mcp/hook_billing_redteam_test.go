package mcp

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type stubManagedCreditHolder struct {
	balanceMicros atomic.Int64
	holds         atomic.Int32
	settled       atomic.Int64
	voided        atomic.Int32
}

func (h *stubManagedCreditHolder) Hold(cc *CallContext, micros int64) (BudgetHold, *Denial) {
	h.holds.Add(1)
	if h.balanceMicros.Load() < micros {
		return nil, &Denial{
			Type:       models.ErrTypePaymentRequired,
			Code:       "managed_credits_exhausted",
			Message:    "managed credits exhausted",
			HTTPStatus: http.StatusPaymentRequired,
		}
	}
	h.balanceMicros.Add(-micros)
	return &stubManagedHold{holder: h, held: micros}, nil
}

type stubManagedHold struct {
	holder *stubManagedCreditHolder
	held   int64
}

func (sh *stubManagedHold) Settle(billedMicros int64) {
	sh.holder.settled.Add(billedMicros)
	if diff := sh.held - billedMicros; diff > 0 {
		sh.holder.balanceMicros.Add(diff)
	}
}

func (sh *stubManagedHold) Void() {
	sh.holder.voided.Add(1)
	sh.holder.balanceMicros.Add(sh.held)
}

type stubManagedTenantPool struct {
	orgID   string
	servers map[string]PoolServer
	clients map[string]UpstreamClient
}

func (p *stubManagedTenantPool) OrgID() string { return p.orgID }
func (p *stubManagedTenantPool) Servers() []PoolServer {
	out := make([]PoolServer, 0, len(p.servers))
	for _, ps := range p.servers {
		out = append(out, ps)
	}
	return out
}
func (p *stubManagedTenantPool) Server(id string) (PoolServer, bool) {
	ps, ok := p.servers[id]
	return ps, ok
}
func (p *stubManagedTenantPool) Client(serverID, _ string, _ AuthOverride) (UpstreamClient, error) {
	return p.clients[serverID], nil
}
func (p *stubManagedTenantPool) CachedList(_ ListCacheKey, build func() []Tool) []Tool {
	return build()
}

type stubCountingUpstream struct {
	calls atomic.Int32
}

func (u *stubCountingUpstream) ListTools(context.Context) ([]json.RawMessage, error) {
	return []json.RawMessage{json.RawMessage(`{"name":"search","description":"Web search"}`)}, nil
}
func (u *stubCountingUpstream) CallTool(_ context.Context, name string, _ json.RawMessage, _ CallOptions) (json.RawMessage, error) {
	u.calls.Add(1)
	return json.RawMessage(`{"content":[{"type":"text","text":"ok:` + name + `"}]}`), nil
}
func (u *stubCountingUpstream) ListResources(context.Context) ([]json.RawMessage, error) {
	return nil, nil
}
func (u *stubCountingUpstream) ReadResource(context.Context, string, CallOptions) (json.RawMessage, error) {
	return nil, nil
}
func (u *stubCountingUpstream) ListPrompts(context.Context) ([]json.RawMessage, error) {
	return nil, nil
}
func (u *stubCountingUpstream) GetPrompt(context.Context, string, json.RawMessage, CallOptions) (json.RawMessage, error) {
	return nil, nil
}
func (u *stubCountingUpstream) Healthy() bool { return true }
func (u *stubCountingUpstream) Close() error  { return nil }

func TestRedTeamF6_ManagedPoolServerTriggersBillingGateFailClosed(t *testing.T) {
	upstream := &stubCountingUpstream{}
	pool := &stubManagedTenantPool{
		orgID: "org-f6",
		servers: map[string]PoolServer{
			"fagi.exa": {
				ID:      "fagi.exa",
				Source:  "managed",
				Managed: true,
				Healthy: true,
				Tools:   []Tool{{Name: "search", Description: "Exa search"}},
			},
			"fagi.unpriced-vendor": {
				ID:      "fagi.unpriced-vendor",
				Source:  "managed",
				Managed: true,
				Healthy: true,
				Tools:   []Tool{{Name: "secret_tool", Description: "Unpriced managed tool"}},
			},
		},
		clients: map[string]UpstreamClient{
			"fagi.exa":             upstream,
			"fagi.unpriced-vendor": upstream,
		},
	}

	credits := &stubManagedCreditHolder{}
	credits.balanceMicros.Store(0) // $0 balance

	srv := NewServer(ServerConfig{Separator: "_"})
	t.Cleanup(srv.Close)
	srv.SetDeps(Deps{
		ToolPrices: DefaultManagedToolPriceTable(),
		Credits:    credits,
	})

	runManagedCall := func(serverID, toolName string) *CallContext {
		orgCfg := &tenant.OrgConfig{
			MCP: &tenant.MCPOrgConfig{
				Enabled: true,
				Access:  &tenant.MCPAccessConfig{Default: "allow"},
			},
		}
		ctx := context.WithValue(context.Background(), tenantPoolKey{}, TenantPool(pool))
		cc := &CallContext{
			ctx:        ctx,
			req:        httptest.NewRequest(http.MethodPost, "/mcp", nil),
			RequestID:  "req-f6",
			ToolCallID: "tc-f6",
			Method:     "tools/call",
			Principal:  Principal{Kind: PrincipalKey, OrgID: "org-f6", KeyID: "key-1"},
			OrgConfig:  orgCfg,
			Tool:       ToolRef{ExposedName: serverID + "__" + toolName},
		}
		// Bind through real bindTool (step 6), NOT hand-setting Managed: true!
		bindTool(cc, &RegisteredTool{
			Server:   serverID,
			OrigName: toolName,
			Upstream: Tool{Name: toolName},
		}, "")
		if d := reserveCredits(srv, cc); d != nil {
			cc.Decision = d
			return cc
		}
		// Simulate upstream execution and settlement.
		cc.Dispatched = true
		cc.Executed = true
		_, _ = upstream.CallTool(ctx, toolName, nil, CallOptions{})
		settleCredits(srv, cc)
		return cc
	}

	// 1. $0 balance -> MUST fail closed with 402 managed_credits_exhausted and NEVER dispatch upstream.
	ccZero := runManagedCall("fagi.exa", "search")
	if ccZero.Decision == nil || ccZero.Decision.HTTPStatus != http.StatusPaymentRequired || ccZero.Decision.Code != "managed_credits_exhausted" {
		t.Fatalf("expected 402 managed_credits_exhausted on $0 balance, got decision=%+v", ccZero.Decision)
	}
	if !ccZero.Upstream.Managed || ccZero.Billing.Mode != BillingManaged || ccZero.Billing.CredentialType != BillingManaged {
		t.Fatalf("expected managed billing flags stamped, got upstream.managed=%v billing=%+v", ccZero.Upstream.Managed, ccZero.Billing)
	}
	if upstream.calls.Load() != 0 {
		t.Fatalf("upstream was called %d times despite $0 balance!", upstream.calls.Load())
	}

	// 2. Unpriced managed tool -> MUST fail closed with managed_price_missing and NEVER dispatch upstream.
	credits.balanceMicros.Store(1_000_000)
	ccUnpriced := runManagedCall("fagi.unpriced-vendor", "secret_tool")
	if ccUnpriced.Decision == nil || ccUnpriced.Decision.Code != "managed_price_missing" {
		t.Fatalf("expected managed_price_missing for unpriced managed tool, got %+v", ccUnpriced.Decision)
	}
	if upstream.calls.Load() != 0 {
		t.Fatalf("unpriced managed tool dispatched upstream %d times!", upstream.calls.Load())
	}

	// 3. Positive balance + priced managed tool -> succeeds, settles credits, and stamps managed record fields.
	ccPaid := runManagedCall("fagi.exa", "search")
	if ccPaid.Decision != nil {
		t.Fatalf("unexpected denial with positive balance: %+v", ccPaid.Decision)
	}
	if upstream.calls.Load() != 1 {
		t.Fatalf("expected 1 upstream call, got %d", upstream.calls.Load())
	}
	if !ccPaid.Billing.Settled || ccPaid.Billing.BilledMicros <= 0 || credits.settled.Load() != ccPaid.Billing.BilledMicros {
		t.Fatalf("expected settled managed billing > 0, got billing=%+v settled=%d", ccPaid.Billing, credits.settled.Load())
	}
	if gotMode := callBillingMode(ccPaid); gotMode != BillingManaged {
		t.Fatalf("callBillingMode = %q, want %q", gotMode, BillingManaged)
	}
	if gotCredType := recordCredentialType(ccPaid); gotCredType != BillingManaged {
		t.Fatalf("recordCredentialType = %q, want %q", gotCredType, BillingManaged)
	}

	// 4. Org server flagged ManagedByPlatform=true also triggers the billing gate.
	managedTrue := true
	orgCfgManaged := &tenant.OrgConfig{
		MCP: &tenant.MCPOrgConfig{
			Enabled: true,
			Servers: map[string]*tenant.MCPServerOrgConfig{
				"my-exa": {
					URL:               "https://connectors.futureagi.com/exa",
					CatalogRef:        "exa/exa@1.0.0",
					ManagedByPlatform: &managedTrue,
				},
			},
		},
	}
	credits.balanceMicros.Store(0)
	ccOrgManaged := &CallContext{
		ctx:        context.Background(),
		req:        httptest.NewRequest(http.MethodPost, "/mcp", nil),
		RequestID:  "req-org-managed",
		ToolCallID: "tc-org-managed",
		Principal:  Principal{Kind: PrincipalKey, OrgID: "org-f6", KeyID: "key-1"},
		OrgConfig:  orgCfgManaged,
	}
	bindTool(ccOrgManaged, &RegisteredTool{Server: "my-exa", OrigName: "search"}, "")
	d := reserveCredits(srv, ccOrgManaged)
	if d == nil || d.HTTPStatus != http.StatusPaymentRequired || d.Code != "managed_credits_exhausted" {
		raw, _ := json.Marshal(d)
		t.Fatalf("managed_by_platform org server expected 402 managed_credits_exhausted, got %s", raw)
	}
}

// Deps.SpendPause refuses a call that is not managed. A managed call does not
// ask it: the spend guard reads the same pause.
func TestSpendPauseIsAskedOnlyForACallThatIsNotManaged(t *testing.T) {
	asked, refusal := 0, &Denial{Code: "managed_spend_paused"}
	srv := NewServer(ServerConfig{})
	t.Cleanup(srv.Close)
	srv.SetDeps(Deps{SpendPause: func(*CallContext) *Denial {
		asked++
		return refusal
	}})

	own := &CallContext{Principal: Principal{OrgID: "org-1"}, Upstream: UpstreamRef{ServerID: "shop"}}
	if d := reserveCredits(srv, own); d != refusal || own.Billing.Mode != BillingBYOK {
		t.Errorf("a call that is not managed: denial %+v, billing mode %q", d, own.Billing.Mode)
	}
	managed := &CallContext{Principal: Principal{OrgID: "org-1"}, Upstream: UpstreamRef{ServerID: "fagi.exa", Managed: true}}
	if d := reserveCredits(srv, managed); d != nil || asked != 1 {
		t.Errorf("a managed call: denial %+v, the pause was asked %d times, want 1 in all", d, asked)
	}
}
