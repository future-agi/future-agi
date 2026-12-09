package budget

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// assertBudgetBlockResponse checks a budget block: 429 insufficient_quota,
// no Retry-After, a message that starts "Budget exceeded for " and carries the
// spend detail (detail) and the recovery sentences.
func assertBudgetBlockResponse(t *testing.T, apiErr *models.APIError, detail string, recovery ...string) {
	t.Helper()
	if apiErr == nil {
		t.Fatal("request admitted, want budget block")
	}
	w := httptest.NewRecorder()
	models.WriteError(w, apiErr)
	var body models.ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	if w.Code != http.StatusTooManyRequests || body.Error.Type != "insufficient_quota" || body.Error.Code != "org_budget_exceeded" {
		t.Fatalf("status/type/code = %d/%s/%s, want 429/insufficient_quota/org_budget_exceeded", w.Code, body.Error.Type, body.Error.Code)
	}
	message := body.Error.Message
	if !strings.HasPrefix(message, "Budget exceeded for ") {
		t.Errorf("message = %q, want it to start \"Budget exceeded for \"", message)
	}
	if !strings.Contains(message, detail) {
		t.Errorf("message = %q, want it to keep the detail %q", message, detail)
	}
	for _, want := range append(recovery, "Raise the limit in Gateway > Budgets") {
		if !strings.Contains(message, want) {
			t.Errorf("message = %q, want it to contain %q", message, want)
		}
	}
	if got := w.Result().Header.Get("Retry-After"); got != "" {
		t.Errorf("Retry-After = %q, want none on a budget block", got)
	}
}

func TestOrgBudgetBlockRecovery(t *testing.T) {
	for _, tc := range []struct {
		name, period, recovery string
	}{
		{"daily", "daily", "resets at 2026-11-26T00:00:00Z"},
		{"weekly", "weekly", "resets at 2026-11-30T00:00:00Z"},
		{"monthly", "monthly", "resets at 2026-12-01T00:00:00Z"},
		{"lifetime", "total", "never resets"},
		{"unspecified (monthly reset)", "unspecified", "resets at 2026-12-01T00:00:00Z"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, _ := r7Plugin(t, &tenant.BudgetsConfig{Enabled: true, OrgLimit: 1, OrgPeriod: tc.period, HardLimit: true})
			// Wednesday 23:59:58.250 UTC. The three periods end on different
			// days, and the positive fractional second must round up.
			p.now = func() time.Time {
				return time.Date(2026, time.November, 25, 18, 59, 58, 250_000_000, time.FixedZone("UTC-5", -5*60*60))
			}
			r7Spend(t, p, "1.25", nil)
			res, _ := r7Ask(p, nil)
			assertBudgetBlockResponse(t, res.Error, "org budget exceeded: spent $1.25 of $1.00 "+tc.period+" limit", "exhausted", tc.recovery)
		})
	}
}

func TestOrgBudgetBlockRecoveryUnavailableStart(t *testing.T) {
	now := time.Date(2026, 11, 25, 23, 59, 58, 0, time.UTC)
	apiErr := orgBudgetBlock("org", "org budget exceeded", "monthly", time.Time{}, now)
	assertBudgetBlockResponse(t, apiErr, "org budget exceeded", "reset time is unknown")
}

func TestHopBudgetBlockRecovery(t *testing.T) {
	for _, tc := range []struct {
		period, reset string
	}{
		{"weekly", "2026-11-30T00:00:00Z"},
		{"unspecified", "2026-12-01T00:00:00Z"},
	} {
		t.Run(tc.period, func(t *testing.T) {
			p, _ := r7Plugin(t, &tenant.BudgetsConfig{
				Enabled: true, DefaultPeriod: tc.period, Teams: map[string]*tenant.BudgetLevelConfig{
					"eng": {Limit: 100, PerModel: map[string]float64{"gpt-4o": 1}},
				},
			})
			p.now = func() time.Time { return time.Date(2026, 11, 29, 23, 59, 59, 500_000_000, time.UTC) }
			team := map[string]string{"key_team": "eng"}
			r7Spend(t, p, "1.25", team)
			rc := r7RC(team)
			rc.Model = "requested-alias"
			apiErr := p.CheckHop(context.Background(), rc, "openai", "gpt-4o")
			assertBudgetBlockResponse(t, apiErr, "team 'eng' per-model budget exceeded for model 'requested-alias' as routed", "exhausted", "resets at "+tc.reset)
			if strings.Contains(apiErr.Message, "gpt-4o") {
				t.Errorf("message mentions routed model: %q", apiErr.Message)
			}
		})
	}
}

func TestDailyCapBlockRecovery(t *testing.T) {
	const largerRequest = "If this request is larger than the cap, reduce the request or raise the cap."
	reset := time.Date(2026, 11, 30, 0, 0, 0, 0, time.UTC)
	admittedAt := reset.Add(-15*time.Second - time.Millisecond)
	for _, tc := range []struct {
		name     string
		now      time.Time
		recovery []string
	}{
		{"before midnight", admittedAt, []string{
			"the available daily budget cannot cover this request",
			"resets at 2026-11-30T00:00:00Z",
		}},
		{"after midnight", reset.Add(time.Second), []string{
			"the available daily budget could not cover this request",
			"reset at 2026-11-30T00:00:00Z",
			"Retry against the new period",
		}},
	} {
		for _, route := range []string{"chat", "native"} {
			t.Run(tc.name+"/"+route, func(t *testing.T) {
				p := capMoneyPlugin(t)
				var rc *models.RequestContext
				if route == "chat" {
					rc = capMoneyRequest(t, "org-a", "key-a", false)
				} else {
					var native *Plugin
					rc, _, native, _ = capNativeFixture(t, false)
					native.SetCapStore(p.capStore)
					p = native
				}
				a := RequestAdmission(rc)
				// The quote exceeds an unused cap; the reservation must check
				// the admission snapshot's day even if its clock has rolled over.
				a.period = admittedAt.Truncate(24 * time.Hour)
				a.agentLimit = -1
				a.keyLimit, a.keyActivation = 1, a.period.Format(time.RFC3339)
				// Native quoting runs before Reserve at admittedAt; midnight may
				// pass before the ledger replies and dailyCapBlock formats the refusal.
				p.now = func() time.Time {
					if !a.quoteReady {
						return admittedAt
					}
					return tc.now
				}
				res := p.ProcessRequest(context.Background(), rc)
				assertBudgetBlockResponse(t, res.Error, "daily model-spend cap:", append(tc.recovery, largerRequest)...)
				if strings.Contains(res.Error.Message, "exhausted") {
					t.Errorf("message calls the unused cap exhausted: %q", res.Error.Message)
				}
			})
		}
	}
}
