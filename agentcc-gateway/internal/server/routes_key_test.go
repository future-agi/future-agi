package server

import (
	"context"
	"encoding/json"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func decodeLimits(t *testing.T, body []byte) map[string]any {
	t.Helper()
	var out map[string]any
	if err := json.Unmarshal(body, &out); err != nil {
		t.Fatalf("decode limits: %v", err)
	}
	return out
}

func TestCanonicalLimitsRouteAndBudgetIsolation(t *testing.T) {
	up := startHookUpstream(t, 0)
	srv, keys, tenants := newCallerAPITestServer(t, up.URL)
	key, raw := keys.Create("limits-key", "victim-user", nil, nil, map[string]string{"org_id": "org-a"})
	key.RateLimitRPM = 7
	key.RateLimitTPM = 11
	key.Metadata["org_id"] = "org-a"
	tenants.Set("org-a", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{
		Enabled: true, OrgLimit: 100, OrgPeriod: "daily", DefaultPeriod: "daily",
		Keys: map[string]*tenant.BudgetLevelConfig{key.ID: {Limit: 10, PerModel: map[string]float64{"model-a": 4, "model-b": 6}}},
	}})
	var spendArgs [][4]string
	srv.SetBudgetLevelSpend(func(org, level, id, period string) (float64, bool) {
		spendArgs = append(spendArgs, [4]string{org, level, id, period})
		return 3, true
	})
	srv.SetBudgetLevelModelSpend(func(org, level, id, period, model string) (float64, bool) {
		if model == "model-a" {
			return 1.5, true
		}
		return 0, true
	})
	w := callerAPIReq(t, srv, http.MethodGet, "/v1/limits", raw, nil)
	if w.Code != http.StatusOK {
		t.Fatalf("GET /v1/limits = %d: %s", w.Code, w.Body)
	}
	got := decodeLimits(t, w.Body.Bytes())
	rates := got["rate_limits"].(map[string]any)
	rpm := rates["rpm"].(map[string]any)
	if rpm["limit"] != float64(7) {
		t.Fatalf("rpm limit = %v, want 7", rpm["limit"])
	}
	reset, err := time.Parse(time.RFC3339Nano, rpm["resets_at"].(string))
	if err != nil {
		t.Fatal(err)
	}
	if reset.Second() != 0 || reset.Nanosecond() != 0 {
		t.Fatalf("reset = %s, want aligned minute", reset)
	}
	budgets := got["budgets"].([]any)
	var modelASpent, modelBSpent any
	for _, rawRow := range budgets {
		row := rawRow.(map[string]any)
		switch row["scope"] {
		case "model":
			if row["id"] == "model-a" {
				modelASpent = row["spent_usd"]
			}
			if row["id"] == "model-b" {
				modelBSpent = row["spent_usd"]
			}
		}
	}
	if modelASpent != 1.5 || modelBSpent != float64(0) {
		t.Fatalf("model spends = %v/%v, want 1.5/0", modelASpent, modelBSpent)
	}
	foundOrgEmpty := false
	for _, a := range spendArgs {
		if a[1] == "org" {
			foundOrgEmpty = a[2] == ""
		}
	}
	if !foundOrgEmpty {
		t.Fatalf("org budget callback args = %v, want empty spend ID", spendArgs)
	}
}

func TestAdminCanonicalLimitsUsageIsolation(t *testing.T) {
	up := startHookUpstream(t, 0)
	srv, keys, tenants := newCallerAPITestServer(t, up.URL)
	key, _ := keys.Create("admin-key", "owner", nil, nil, map[string]string{"org_id": "org-a"})
	tenants.Set("org-a", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 2}})
	admin := "admin-caller-api-token"
	path := "/-/orgs/org-a/limits/usage?org_id=org-a&key_id=" + key.ID
	if w := callerAPIReq(t, srv, http.MethodGet, path, admin, nil); w.Code != http.StatusOK {
		t.Fatalf("admin happy = %d: %s", w.Code, w.Body)
	}
	if w := callerAPIReq(t, srv, http.MethodGet, "/-/orgs/org-b/limits/usage?org_id=org-b&key_id="+key.ID, admin, nil); w.Code != http.StatusForbidden {
		t.Fatalf("cross org = %d, want 403", w.Code)
	}
	key.Metadata["org_id"] = ""
	if w := callerAPIReq(t, srv, http.MethodGet, path, admin, nil); w.Code != http.StatusForbidden {
		t.Fatalf("empty org metadata = %d, want 403", w.Code)
	}
	if w := callerAPIReq(t, srv, http.MethodGet, "/-/orgs/org-a/limits/usage?org_id=org-a&key_id=missing", admin, nil); w.Code != http.StatusNotFound {
		t.Fatalf("missing key = %d, want 404", w.Code)
	}
}

func TestCanonicalLimitsLegacyManagedKeyPrecedesOrgLedger(t *testing.T) {
	up := startHookUpstream(t, 0)
	srv, keys, tenants := newCallerAPITestServer(t, up.URL)
	key, raw := keys.Create("managed-key", "owner", nil, nil, map[string]string{"org_id": "org-a"})
	key.KeyType = "managed"
	key.SetBalanceMicros(2_500_000)
	memory := billing.NewMemoryLedger()
	if _, err := memory.Grant(context.Background(), "org-a", billing.GrantPush{GrantedTotalMicros: 9_000_000, Version: 1}); err != nil {
		t.Fatal(err)
	}
	ledger := creditsplugin.NewOrgLedger(memory)
	srv.EnableManaged(ManagedSettings{Ledger: ledger})
	tenants.Set("org-a", &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}})
	w := callerAPIReq(t, srv, http.MethodGet, "/v1/limits", raw, nil)
	if w.Code != http.StatusOK {
		t.Fatalf("GET /v1/limits = %d: %s", w.Code, w.Body)
	}
	credits := decodeLimits(t, w.Body.Bytes())["credits"].(map[string]any)
	if credits["balance_usd"] != 2.5 {
		t.Fatalf("credits = %v, want legacy 2.5", credits)
	}
}

func TestCanonicalLimitsDoesNotTrustOwnerForPersonalPools(t *testing.T) {
	up := startHookUpstream(t, 0)
	srv, keys, tenants := newCallerAPITestServer(t, up.URL)
	mgr, err := accountpool.NewManager(nil, nil, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	_, err = mgr.CreateAccount(accountpool.Caller{WorkspaceID: "org-a", UserID: "victim-user"}, accountpool.CreateAccountRequest{Provider: "google", Label: "victim", AuthType: accountpool.AuthTypeOAuth2, Scope: accountpool.ScopePersonal, OAuthAccessToken: "token", Models: []string{"gemini-2.5-flash"}})
	if err != nil {
		t.Fatal(err)
	}
	srv.accountPoolMgr = mgr
	key, raw := keys.Create("attacker", "victim-user", nil, nil, map[string]string{"org_id": "org-a"})
	tenants.Set("org-a", &tenant.OrgConfig{})
	w := callerAPIReq(t, srv, http.MethodGet, "/v1/limits", raw, nil)
	if w.Code != http.StatusOK {
		t.Fatalf("GET /v1/limits = %d: %s", w.Code, w.Body)
	}
	pools := decodeLimits(t, w.Body.Bytes())["account_pools"].([]any)
	if len(pools) != 1 {
		t.Fatalf("account_pools = %v", pools)
	}
	models := pools[0].(map[string]any)["models"].([]any)
	if len(models) != 0 {
		t.Fatalf("victim personal models leaked: %v", models)
	}
	_ = key
}

func TestCanonicalLimitsRunsWithoutRateLimiter(t *testing.T) {
	up := startHookUpstream(t, 0)
	srv, keys, tenants := newCallerAPITestServer(t, up.URL)
	key, raw := keys.Create("limits-key", "owner", nil, nil, map[string]string{"org_id": "org-a"})
	key.RateLimitRPM = 13
	tenants.Set("org-a", &tenant.OrgConfig{})
	if srv.rateLimiter != nil {
		t.Fatal("test server unexpectedly has a rate limiter")
	}
	w := callerAPIReq(t, srv, http.MethodGet, "/v1/limits", raw, nil)
	if w.Code != http.StatusOK {
		t.Fatalf("GET /v1/limits = %d: %s", w.Code, w.Body)
	}
	if limit := decodeLimits(t, w.Body.Bytes())["rate_limits"].(map[string]any)["rpm"].(map[string]any)["limit"]; limit != float64(13) {
		t.Fatalf("rpm = %v, want 13", limit)
	}
}
