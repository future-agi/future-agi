package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
)

// GET /-/keys/{id} reports a budgeted key's spend, read from the same store
// the keyscope plugin enforces it with, so the platform can tell a key that
// spent its grant from one that failed for another reason.

func createKeyFor(t *testing.T, h *KeyHandlers, body string) string {
	t.Helper()
	req := httptest.NewRequest(http.MethodPost, "/-/keys", strings.NewReader(body))
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()
	h.CreateKey(rec, req)
	if rec.Code != http.StatusCreated {
		t.Fatalf("create: %d %s", rec.Code, rec.Body.String())
	}
	var created struct {
		ID string `json:"id"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &created); err != nil || created.ID == "" {
		t.Fatalf("decode create: %v %s", err, rec.Body.String())
	}
	return created.ID
}

func getKeyBudget(t *testing.T, h *KeyHandlers, id string) (map[string]interface{}, bool) {
	t.Helper()
	req := httptest.NewRequest(http.MethodGet, "/-/keys/"+id, nil)
	req.URL.RawQuery = "key_id=" + id
	setAdminAuth(req, "admin-secret")
	rec := httptest.NewRecorder()
	h.GetKey(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("get: %d %s", rec.Code, rec.Body.String())
	}
	var body map[string]interface{}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("decode get: %v", err)
	}
	budget, ok := body["budget"].(map[string]interface{})
	return budget, ok
}

const grantKeyBody = `{"name":"sandbox-run","metadata":{"ephemeral":"true","budget_limit_usd":"2.50","budget_period":"grant"}}`

func TestGetKey_ReportsGrantSpend(t *testing.T) {
	h := newTestHandlers("admin-secret")
	spend := ks.NewSpend(nil)
	h.SetKeyScopeSpend(spend)
	id := createKeyFor(t, h, grantKeyBody)
	b, _ := ks.ParseBudget(map[string]string{"budget_limit_usd": "2.50", "budget_period": "grant"})
	spend.Record("", id, b, 1_750_000, time.Now())

	budget, ok := getKeyBudget(t, h, id)
	if !ok {
		t.Fatal("budgeted key has no budget in GET /-/keys/{id}")
	}
	if budget["state"] != "ok" || budget["period"] != "grant" || budget["limit_usd"] != 2.5 || budget["spent_usd"] != 1.75 {
		t.Fatalf("budget = %v, want ok grant 2.5 spent 1.75", budget)
	}
}

func TestGetKey_ReportsUnreadableGrantSpend(t *testing.T) {
	for name, spend := range map[string]*ks.Spend{
		"store unreachable": ks.NewSpend(ks.UnreachableSpend{}),
		"no spend store":    nil,
	} {
		t.Run(name, func(t *testing.T) {
			h := newTestHandlers("admin-secret")
			if spend != nil {
				h.SetKeyScopeSpend(spend)
			}
			id := createKeyFor(t, h, grantKeyBody)
			budget, ok := getKeyBudget(t, h, id)
			if !ok {
				t.Fatal("budgeted key has no budget in GET /-/keys/{id}")
			}
			if budget["state"] != "unreadable" {
				t.Fatalf("budget = %v, want state unreadable", budget)
			}
			if _, has := budget["spent_usd"]; has {
				t.Fatalf("unreadable budget reports spent_usd: %v", budget)
			}
		})
	}
}

func TestGetKey_UnbudgetedKeyHasNoBudget(t *testing.T) {
	h := newTestHandlers("admin-secret")
	h.SetKeyScopeSpend(ks.NewSpend(nil))
	id := createKeyFor(t, h, `{"name":"plain","metadata":{"ephemeral":"true"}}`)
	if budget, ok := getKeyBudget(t, h, id); ok {
		t.Fatalf("unbudgeted key reports a budget: %v", budget)
	}
}

func TestGetKey_ReportsInvalidBudget(t *testing.T) {
	for name, body := range map[string]string{
		"limit not a number": `{"name":"bad-limit","metadata":{"budget_limit_usd":"lots","budget_period":"grant"}}`,
		"unknown period":     `{"name":"bad-period","metadata":{"budget_limit_usd":"2.50","budget_period":"forever"}}`,
		"period only":        `{"name":"no-limit","metadata":{"budget_period":"grant"}}`,
	} {
		t.Run(name, func(t *testing.T) {
			h := newTestHandlers("admin-secret")
			h.SetKeyScopeSpend(ks.NewSpend(nil))
			id := createKeyFor(t, h, body)
			budget, ok := getKeyBudget(t, h, id)
			if !ok {
				t.Fatal("key with budget entries has no budget in GET /-/keys/{id}")
			}
			if budget["state"] != "invalid" {
				t.Fatalf("budget = %v, want state invalid", budget)
			}
			for _, field := range []string{"limit_usd", "spent_usd"} {
				if _, has := budget[field]; has {
					t.Fatalf("invalid budget reports %s: %v", field, budget)
				}
			}
		})
	}
}
