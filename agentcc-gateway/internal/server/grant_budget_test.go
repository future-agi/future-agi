package server

// FA-3: a per-deployment grant (period "grant") is held to its own cap for
// its whole life, and the workspace and org budgets still apply to every
// grant call: grants each under their own cap cannot together pass them.

import (
	"encoding/json"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	keyscopeplugin "github.com/futureagi/agentcc-gateway/internal/plugins/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// newGrantServer is a gateway with two grant keys of one org, each with a
// $2.00 whole-life cap, the budget plugin, and either a workspace budget
// (the gateway's global budget) or the org's own budget of $2.00. Each call
// on budgetedResponsesUpstream costs $1.25.
func newGrantServer(t *testing.T, upstreamURL string, orgBudget bool) *Server {
	t.Helper()
	meta := func() map[string]string {
		return map[string]string{"org_id": budgetStreamOrg, "scopes": "models",
			"budget_limit_usd": "2.00", "budget_period": "grant"}
	}
	cfg := config.DefaultConfig()
	cfg.Admin.Token = "grant-budget-admin-token-0123456789abcdef"
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "grant-one", Key: budgetStreamKey, KeyType: "internal", Metadata: meta()},
		{Name: "grant-two", Key: budgetStreamKey2, KeyType: "internal", Metadata: meta()},
	}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: upstreamURL, APIKey: "dummy", APIFormat: "openai", Models: []string{"gpt-4o"}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	tenants := tenant.NewStore()
	budgets := config.BudgetsConfig{}
	if orgBudget {
		tenants.Set(budgetStreamOrg, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{
			Enabled: true, OrgLimit: 2.00, OrgPeriod: "monthly", HardLimit: true}})
	} else {
		tenants.Set(budgetStreamOrg, &tenant.OrgConfig{})
		budgets = config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly",
			Org: &config.BudgetLevelConfig{Limit: 2.00}}
	}
	keyStore := auth.NewKeyStore(cfg.Auth)
	mdb := testModelDBPtr()
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), costplugin.New(true, mdb.Load, nil, nil),
		keyscopeplugin.New(keyStore, ks.NewSpend(nil)),
		budgetplugin.New(budgetpkg.NewTracker(budgets), nil, budgets.Enabled, tenants))
	srv := New(cfg, "", registry, engine, keyStore, nil, nil, metrics.NewRegistry(), mdb, tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv
}

// FA-3 (b): grant A and grant B spend $1.25 each, under their own $2.00
// caps but $2.50 together; the next call is refused by the workspace budget
// (budget_exceeded), or by the org's (org_budget_exceeded), not let through.
func TestGrantsStillHeldToWorkspaceAndOrgBudgets(t *testing.T) {
	for _, c := range []struct {
		name      string
		orgBudget bool
		code      string
	}{{"workspace", false, "budget_exceeded"}, {"org", true, "org_budget_exceeded"}} {
		t.Run(c.name, func(t *testing.T) {
			var calls atomic.Int32
			up := budgetedResponsesUpstream(t, "completed", &calls)
			srv := newGrantServer(t, up.URL, c.orgBudget)
			const body = `{"model":"gpt-4o","input":"hi"}`
			for i, key := range []string{budgetStreamKey, budgetStreamKey2} {
				if w := postAs(srv, key, "/v1/responses", body); w.Code != http.StatusOK {
					t.Fatalf("grant %d's first call: %d %.300s", i+1, w.Code, w.Body.String())
				}
			}
			before := calls.Load()
			w := postAs(srv, budgetStreamKey, "/v1/responses", body)
			if w.Code != http.StatusTooManyRequests || !strings.Contains(w.Body.String(), `"`+c.code+`"`) {
				t.Fatalf("a call past the %s budget: %d %.300s, want 429 %s", c.name, w.Code, w.Body.String(), c.code)
			}
			if n := calls.Load() - before; n != 0 {
				t.Fatalf("a call refused for the %s budget reached the upstream", c.name)
			}
		})
	}
}

// FA-3 (c): only the control plane sets the grant period. It may create a
// key with it (POST /-/keys, the platform's path); no update can set it on a
// key, change it, or lift it.
func TestOnlyTheControlPlaneSetsTheGrantPeriod(t *testing.T) {
	srv, ids, _ := newOrgBindingServer(t)
	w := bindingCall(t, srv, http.MethodPost, "/-/keys",
		`{"name":"grant","metadata":{"org_id":"`+bindingOrgA+`","scopes":"models","budget_limit_usd":"2","budget_period":"grant"}}`)
	if w.Code != http.StatusCreated {
		t.Fatalf("control-plane create of a grant key: %d %s", w.Code, w.Body.String())
	}
	var created struct {
		ID string `json:"id"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &created); err != nil || created.ID == "" {
		t.Fatalf("decode create: %v %s", err, w.Body.String())
	}
	grantID := created.ID
	for _, c := range []struct{ id, metadata string }{
		{ids[bindingOrgA], `{"budget_limit_usd":"100","budget_period":"grant"}`}, // set grant on a plain key
		{grantID, `{"budget_period":"monthly"}`},                                 // move a grant to a resetting period
		{grantID, `{"budget_limit_usd":"100"}`},                                  // raise its cap
	} {
		w := bindingCall(t, srv, http.MethodPut, "/-/keys/"+c.id, `{"metadata":`+c.metadata+`}`)
		if w.Code != http.StatusConflict {
			t.Fatalf("PUT %s %s: %d %s, want 409", c.id, c.metadata, w.Code, w.Body.String())
		}
	}
	if md := srv.keyStore.Get(grantID).Metadata; md["budget_period"] != "grant" || md["budget_limit_usd"] != "2" {
		t.Fatalf("the grant key's budget changed: %v", md)
	}
	if _, set := srv.keyStore.Get(ids[bindingOrgA]).Metadata["budget_period"]; set {
		t.Fatal("an update set a budget period on a plain key")
	}
}
