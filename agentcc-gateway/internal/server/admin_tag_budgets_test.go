package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestAdminReadsWhatATagBudgetCounted(t *testing.T) {
	const admin = "admin-test-token"
	srv, keys, tenants, budget := keyBudgetGateway(t)
	srv.cfg.Admin.Token = admin
	key, raw := keys.Create("ward-a", "alice", nil, nil, map[string]string{"org_id": "org-a"})
	key.KeyType = "internal"
	tenants.Set("org-a", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{
		Enabled: true, DefaultPeriod: "daily",
		Tags: map[string]*tenant.BudgetLevelConfig{"season:winter": {Limit: 5}, "season:summer": {Limit: 5, Period: "weekly"}},
	}})
	read := func(token string) (int, map[string]tagBudgetSpend) {
		t.Helper()
		r := httptest.NewRequest(http.MethodGet, "/-/orgs/org-a/budgets/tags", nil)
		r.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		srv.AdminHandler().ServeHTTP(w, r)
		var answer struct {
			Tags map[string]tagBudgetSpend `json:"tags"`
		}
		_ = json.Unmarshal(w.Body.Bytes(), &answer)
		return w.Code, answer.Tags
	}
	if code, _ := read("wrong"); code != http.StatusUnauthorized {
		t.Fatalf("a wrong token = %d", code)
	}

	w := callerAPIReq(t, srv, http.MethodPost, "/v1/chat/completions", raw, map[string]any{
		"model": "gpt-4o", "max_tokens": 4, "messages": []map[string]string{{"role": "user", "content": "hi"}},
	}, "x-agentcc-tags", "season:winter")
	if w.Code != http.StatusOK {
		t.Fatalf("chat = %d: %s", w.Code, w.Body)
	}

	code, tags := read(admin)
	if code != http.StatusOK || len(tags) != 2 {
		t.Fatalf("%d, %v", code, tags)
	}
	if one := tags["season:winter"]; one.Period != "daily" || one.SpentUSD == nil || *one.SpentUSD <= 0 {
		t.Errorf("the tag of the request: %+v", one)
	}
	if one := tags["season:summer"]; one.Period != "weekly" || one.SpentUSD == nil || *one.SpentUSD != 0 {
		t.Errorf("another tag: %+v", one)
	}
	budget.RequireSpendSeed()
	if _, tags = read(admin); tags["season:winter"].SpentUSD != nil {
		t.Errorf("a spend before it is read after a start: %v", *tags["season:winter"].SpentUSD)
	}
}
