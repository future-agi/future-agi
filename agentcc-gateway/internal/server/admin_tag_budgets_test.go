package server

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"slices"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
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
	// Without Redis this gateway counts from its start on, which was inside the day.
	if one := tags["season:winter"]; one.Period != "daily" || one.SpentUSD != nil || one.CountsSince == nil || time.Since(*one.CountsSince) > time.Hour {
		t.Errorf("right after a start: %+v", one)
	}

	srv.SetTagBudgetSpend(func(org, key, period string) (float64, bool, time.Time) {
		usd, known := budget.LevelSpend(org, budgetplugin.LevelRequestTag, key, period)
		return usd, known, time.Time{}
	})
	_, tags = read(admin)
	if one := tags["season:winter"]; one.SpentUSD == nil || *one.SpentUSD <= 0 || one.CountsSince != nil {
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

// A tag in x-agentcc-tags counts whatever route the request takes. One that is not
// valid is still served where it was served before the header was read.
func TestATagInTheHeaderCountsOnEveryRoute(t *testing.T) {
	messages := []map[string]string{{"role": "user", "content": "hi"}}
	routes := map[string]struct {
		path string
		body map[string]any
	}{
		"chat":            {"/v1/chat/completions", map[string]any{"model": "gpt-4o", "max_tokens": 4, "messages": messages}},
		"messages":        {"/v1/messages", map[string]any{"model": "gpt-4o", "max_tokens": 4, "messages": messages}},
		"messages stream": {"/v1/messages", map[string]any{"model": "gpt-4o", "max_tokens": 4, "messages": messages, "stream": true}},
		"responses":       {"/v1/responses", map[string]any{"model": "gpt-4o", "input": "hi"}},
		"gemini": {"/v1beta/models/gpt-4o:generateContent", map[string]any{
			"contents": []any{map[string]any{"role": "user", "parts": []any{map[string]string{"text": "hi"}}}}}},
	}
	chat := startHookUpstream(t, 0)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/responses" {
			chat.Config.Handler.ServeHTTP(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"resp_1","object":"response","status":"completed","model":"gpt-4o","output":[],"usage":{"input_tokens":3,"output_tokens":1,"total_tokens":4}}`))
	}))
	t.Cleanup(upstream.Close)
	for name, route := range routes {
		t.Run(name, func(t *testing.T) {
			srv, keys, tenants, budget := keyBudgetGatewayAt(t, upstream.URL)
			key, raw := keys.Create("ward-a", "alice", nil, nil, map[string]string{"org_id": "org-a"})
			key.KeyType = "internal"
			tenants.Set("org-a", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{
				Enabled: true, DefaultPeriod: "daily",
				Tags: map[string]*tenant.BudgetLevelConfig{"season:winter": {Limit: 0.0001, RequestTags: true}},
			}})
			call := func(tags string) int {
				return callerAPIReq(t, srv, http.MethodPost, route.path, raw, route.body, "x-agentcc-tags", tags).Code
			}
			spent := func() float64 {
				usd, _ := budget.LevelSpend("org-a", budgetplugin.LevelRequestTag, "season:winter", "daily")
				return usd
			}
			if code := call("paid, season:summer"); code != http.StatusOK || spent() != 0 {
				t.Fatalf("another tag = %d, counted %v", code, spent())
			}
			if code := call("paid, season:winter"); code != http.StatusOK || spent() <= 0 {
				t.Fatalf("the tag = %d, counted %v", code, spent())
			}
			if code := call("season:winter"); code != http.StatusTooManyRequests {
				t.Errorf("past the limit = %d", code)
			}
			want := http.StatusOK
			if name == "chat" {
				want = http.StatusBadRequest // as before
			}
			if code := call("not a valid tag!"); code != want {
				t.Errorf("a tag that is not valid = %d, want %d", code, want)
			}
		})
	}
}

// The cost of a background response is known after its request has ended. Until
// then only the tags with a budget are stored, and nothing else that the caller sent.
func TestABackgroundResponseKeepsItsTagsWithABudget(t *testing.T) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Agent.Tags = []string{"season:winter", "season:summer"}
	rc.Metadata["team"], rc.Metadata["note"] = "core", "kept nowhere"
	rc.CustomMetadataKeys = []string{"team", "note"}
	level := &tenant.BudgetLevelConfig{Limit: 1}
	org := &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{
		Tags: map[string]*tenant.BudgetLevelConfig{"season:winter": level, "team:core": level},
	}}
	stored := backgroundPayer(rc, org)
	for _, none := range [][]byte{stored, backgroundPayer(rc, nil), backgroundPayer(rc, &tenant.OrgConfig{})} {
		if bytes.Contains(none, []byte("kept nowhere")) || bytes.Contains(none, []byte("summer")) {
			t.Errorf("the payer holds what has no budget: %s", none)
		}
	}
	var payer responsePayer
	if err := json.Unmarshal(stored, &payer); err != nil {
		t.Fatal(err)
	}
	late := payer.lateRequest()
	defer late.Release()
	if got := budgetplugin.RequestTagKeys(late); !slices.Equal(got, []string{"season:winter", "team:core"}) {
		t.Errorf("the late cost counts for %v", got)
	}
	if len(late.Agent.Tags) > 0 {
		t.Errorf("its log entry names tags: %v", late.Agent.Tags)
	}
}
