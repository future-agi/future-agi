package budget

import (
	"context"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A budget block is HTTP 429 of type insufficient_quota (OpenAI's answer to
// an exhausted quota), never a rate limit and never with a Retry-After. The
// message says which budget and how to raise it.

// assertInsufficientQuota checks the wire shape of a budget block.
func assertInsufficientQuota(t *testing.T, apiErr *models.APIError, code, scope string) budgetRefusalBody {
	t.Helper()
	got := writeBudgetBlock(t, apiErr)
	if got.status != http.StatusTooManyRequests {
		t.Errorf("status = %d, want 429", got.status)
	}
	if got.error["type"] != "insufficient_quota" || got.error["code"] != code {
		t.Errorf("error.type/code = %v/%v, want insufficient_quota/%s", got.error["type"], got.error["code"], code)
	}
	if got.retry != "" {
		t.Errorf("Retry-After = %q, want none on a budget block", got.retry)
	}
	msg, _ := got.error["message"].(string)
	if !strings.HasPrefix(msg, "Budget exceeded for "+scope+". Raise the limit in Gateway > Budgets") {
		t.Errorf("error.message = %q, want it to start \"Budget exceeded for %s. Raise the limit in Gateway > Budgets\"", msg, scope)
	}
	for _, field := range []string{"cause", "next"} {
		if s, _ := got.error[field].(string); s == "" {
			t.Errorf("error.%s missing", field)
		}
	}
	ref, _ := got.error["refusal"].(map[string]any)
	if ref["kind"] != "limit" || ref["code"] != "GATEWAY_BUDGET_EXHAUSTED" {
		t.Errorf("error.refusal = %v, want the budget refusal kept", ref)
	}
	return got
}

func TestBudgetExceededOrgBlockIsInsufficientQuota(t *testing.T) {
	for _, period := range []string{"daily", "monthly", "total"} {
		t.Run(period, func(t *testing.T) {
			p, _ := r7Plugin(t, &tenant.BudgetsConfig{Enabled: true, OrgLimit: 1, OrgPeriod: period, HardLimit: true})
			r7Spend(t, p, "1.25", nil)
			res, _ := r7Ask(p, nil)
			got := assertInsufficientQuota(t, res.Error, "org_budget_exceeded", "org")
			msg := got.error["message"].(string)
			if period == "total" {
				if strings.Contains(msg, "wait for the period to reset") {
					t.Errorf("a total budget never resets, message = %q", msg)
				}
				if !strings.Contains(msg, "never resets") {
					t.Errorf("message = %q, want it to say the budget never resets", msg)
				}
			} else if !strings.Contains(msg, "or wait for the period to reset.") {
				t.Errorf("message = %q, want it to say to wait for the period to reset", msg)
			}
			if !strings.Contains(msg, "spent $1.25 of $1.00") {
				t.Errorf("message = %q, want the spend detail kept", msg)
			}
		})
	}
}

func TestBudgetExceededTeamBlockNamesItsScope(t *testing.T) {
	p, _ := r7Plugin(t, &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "weekly",
		Teams: map[string]*tenant.BudgetLevelConfig{"eng": {Limit: 1, Hard: boolPtr(true)}}})
	team := map[string]string{"key_team": "eng"}
	r7Spend(t, p, "1.25", team)
	res, _ := r7Ask(p, team)
	assertInsufficientQuota(t, res.Error, "org_budget_exceeded", "team 'eng'")
}

func TestBudgetExceededOrgHopIsInsufficientQuota(t *testing.T) {
	p, _ := r7Plugin(t, &tenant.BudgetsConfig{
		Enabled: true, DefaultPeriod: "weekly", Teams: map[string]*tenant.BudgetLevelConfig{
			"eng": {Limit: 100, Hard: boolPtr(true), PerModel: map[string]float64{"gpt-4o": 1}},
		},
	})
	team := map[string]string{"key_team": "eng"}
	r7Spend(t, p, "1.25", team)
	rc := r7RC(team)
	rc.Model = "requested-alias"
	assertInsufficientQuota(t, p.CheckHop(context.Background(), rc, "openai", "gpt-4o"), "org_budget_exceeded", "team 'eng'")
}

func TestBudgetExceededConfigFileBudgetIsInsufficientQuota(t *testing.T) {
	newPlugin := func() *Plugin {
		tracker := budgetpkg.NewTracker(config.BudgetsConfig{
			Enabled: true, DefaultPeriod: "weekly",
			Teams: map[string]config.BudgetLevelConfig{"eng": {Limit: 0.000001, Hard: boolPtr(true), PerModel: map[string]float64{"gpt-4o": 0.000001}}},
		})
		p := New(tracker, testPricing(), true, nil)
		p.now = func() time.Time { return r7Now }
		return p
	}
	team := map[string]string{"key_team": "eng"}
	t.Run("request", func(t *testing.T) {
		p := newPlugin()
		r7Spend(t, p, "1.00", team)
		res := p.ProcessRequest(context.Background(), r7RC(team))
		got := assertInsufficientQuota(t, res.Error, "budget_exceeded", "team 'eng'")
		if !strings.Contains(got.error["message"].(string), "has spent $") {
			t.Errorf("message = %q, want the spend detail kept", got.error["message"])
		}
	})
	t.Run("hop", func(t *testing.T) {
		p := newPlugin()
		r7Spend(t, p, "1.00", team)
		rc := r7RC(team)
		rc.Model = "requested-alias"
		assertInsufficientQuota(t, p.CheckHop(context.Background(), rc, "openai", "gpt-4o"), "budget_exceeded", "a fallback model of 'requested-alias'")
	})
}

func TestBudgetExceededDailyCapIsInsufficientQuota(t *testing.T) {
	reset := time.Date(2026, 11, 30, 0, 0, 0, 0, time.UTC)
	admittedAt := reset.Add(-15*time.Second - time.Millisecond)
	a, e := ResolveAdmission(auth.Identity{OrgID: "org-a", KeyID: "key-a"}, capMoneyConfig(), time.Now().Add(time.Minute))
	if e != nil {
		t.Fatal(e)
	}
	a.period = admittedAt.Truncate(24 * time.Hour)
	p := New(nil, nil, false, nil)
	p.now = func() time.Time { return admittedAt }
	got := assertInsufficientQuota(t, p.dailyCapBlock(a, "agent:worker"), "org_budget_exceeded", "daily model-spend cap")
	if got.error["metadata"] == nil {
		t.Error("error.metadata dropped from the cap refusal")
	}
}

// The throttle and the held state are not budget blocks.
func TestBudgetThrottleAndHoldKeepTheirTypes(t *testing.T) {
	p, _ := r7Plugin(t, &tenant.BudgetsConfig{Enabled: true, OrgLimit: 0.000001, Action: "throttle", ThrottleRPM: 1})
	r7Spend(t, p, "1.00", nil)
	if res, _ := r7Ask(p, nil); res.Error != nil {
		t.Fatalf("first throttle slot refused: %s", res.Error.Code)
	}
	res, _ := r7Ask(p, nil)
	got := writeBudgetBlock(t, res.Error)
	if got.status != 429 || got.error["type"] != "rate_limit_error" || got.error["code"] != "budget_throttled" || got.retry == "" {
		t.Errorf("throttle = %d %v/%v Retry-After %q, want 429 rate_limit_error/budget_throttled with Retry-After", got.status, got.error["type"], got.error["code"], got.retry)
	}

	held := writeBudgetBlock(t, capStateUnavailable())
	if held.status != 503 || held.error["code"] != "budget_state_unavailable" {
		t.Errorf("held = %d %v, want 503 budget_state_unavailable", held.status, held.error["code"])
	}
}
