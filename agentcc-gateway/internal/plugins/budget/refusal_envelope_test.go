package budget

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// budgetRefusalBody is a budget block as the client reads it: status,
// Retry-After and the error object as raw JSON fields.
type budgetRefusalBody struct {
	status int
	retry  string
	error  map[string]any
}

func writeBudgetBlock(t *testing.T, apiErr *models.APIError) budgetRefusalBody {
	t.Helper()
	if apiErr == nil {
		t.Fatal("request admitted, want a budget block")
	}
	w := httptest.NewRecorder()
	models.WriteError(w, apiErr)
	var body struct {
		Error map[string]any `json:"error"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	return budgetRefusalBody{w.Code, w.Result().Header.Get("Retry-After"), body.Error}
}

// assertBudgetRefusalEnvelope checks the OpenAI-compatible fields are what
// they were (status, type, code, message, param) and that the block adds
// cause, next and the refusal marker, and nothing else.
func assertBudgetRefusalEnvelope(t *testing.T, apiErr *models.APIError, code string, retryable bool, resetsAt string) budgetRefusalBody {
	t.Helper()
	got := writeBudgetBlock(t, apiErr)
	if got.status != http.StatusTooManyRequests {
		t.Errorf("status = %d, want 429", got.status)
	}
	if got.error["type"] != "insufficient_quota" || got.error["code"] != code {
		t.Errorf("error.type/code = %v/%v, want insufficient_quota/%s", got.error["type"], got.error["code"], code)
	}
	if got.error["message"] != apiErr.Message || got.error["message"] == "" {
		t.Errorf("error.message = %v, want the block's message %q", got.error["message"], apiErr.Message)
	}
	if v, ok := got.error["param"]; !ok || v != nil {
		t.Errorf("error.param = %v (present %v), want null", v, ok)
	}
	var keys []string
	for k := range got.error {
		if k != "metadata" {
			keys = append(keys, k)
		}
	}
	sort.Strings(keys)
	if strings.Join(keys, ",") != "cause,code,message,next,param,refusal,type" {
		t.Errorf("error keys = %v, want the legacy fields plus cause, next and refusal", keys)
	}
	for _, field := range []string{"cause", "next"} {
		s, _ := got.error[field].(string)
		if s == "" {
			t.Errorf("error.%s missing", field)
		}
	}
	ref, _ := got.error["refusal"].(map[string]any)
	if ref["kind"] != "limit" || ref["code"] != "GATEWAY_BUDGET_EXHAUSTED" || ref["retryable"] != retryable {
		t.Errorf("error.refusal = %v, want kind limit, code GATEWAY_BUDGET_EXHAUSTED, retryable %v", ref, retryable)
	}
	if resetsAt == "" {
		if _, ok := ref["resets_at"]; ok {
			t.Errorf("error.refusal.resets_at = %v, want none", ref["resets_at"])
		}
	} else {
		if ref["resets_at"] != resetsAt {
			t.Errorf("error.refusal.resets_at = %v, want %s", ref["resets_at"], resetsAt)
		}
		if next, _ := got.error["next"].(string); !strings.Contains(next, resetsAt) {
			t.Errorf("error.next = %q, want it to name the reset time %s", next, resetsAt)
		}
	}
	return got
}

// assertNoTenantNames checks cause and next name no tenant-chosen value.
func assertNoTenantNames(t *testing.T, got budgetRefusalBody, names ...string) {
	t.Helper()
	for _, field := range []string{"cause", "next"} {
		s, _ := got.error[field].(string)
		for _, name := range names {
			if strings.Contains(s, name) {
				t.Errorf("error.%s = %q names %q", field, s, name)
			}
		}
	}
}

func TestBudgetRefusalEnvelopeOrgBlock(t *testing.T) {
	for _, tc := range []struct {
		name, period, resetsAt string
		retryable              bool
	}{
		{"daily", "daily", "2026-11-26T00:00:00Z", true},
		{"monthly", "monthly", "2026-12-01T00:00:00Z", true},
		{"lifetime", "total", "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, _ := r7Plugin(t, &tenant.BudgetsConfig{Enabled: true, OrgLimit: 1, OrgPeriod: tc.period, HardLimit: true})
			p.now = func() time.Time {
				return time.Date(2026, time.November, 25, 23, 59, 58, 250_000_000, time.UTC)
			}
			r7Spend(t, p, "1.25", nil)
			res, _ := r7Ask(p, nil)
			got := assertBudgetRefusalEnvelope(t, res.Error, "org_budget_exceeded", tc.retryable, tc.resetsAt)
			if got.retry != "" {
				t.Errorf("Retry-After = %q, want none on a budget block", got.retry)
			}
			if msg := got.error["message"].(string); !strings.HasPrefix(msg, "Budget exceeded for org. ") || !strings.Contains(msg, "org budget exceeded: spent $1.25 of $1.00 "+tc.period+" limit") {
				t.Errorf("error.message = %q, want the budget sentence and the spend detail", got.error["message"])
			}
			assertNoTenantNames(t, got, r7Org)
		})
	}
}

func TestBudgetRefusalEnvelopeOrgBlockUnknownReset(t *testing.T) {
	now := time.Date(2026, 11, 25, 23, 59, 58, 0, time.UTC)
	got := assertBudgetRefusalEnvelope(t, orgBudgetBlock("org", "org budget exceeded", "monthly", time.Time{}, now), "org_budget_exceeded", true, "")
	if got.retry != "" {
		t.Errorf("Retry-After = %q, want none", got.retry)
	}
}

func TestBudgetRefusalEnvelopeTeamHop(t *testing.T) {
	p, _ := r7Plugin(t, &tenant.BudgetsConfig{
		Enabled: true, DefaultPeriod: "weekly", Teams: map[string]*tenant.BudgetLevelConfig{
			"eng-secret-team": {Limit: 100, PerModel: map[string]float64{"gpt-4o": 1}},
		},
	})
	p.now = func() time.Time { return time.Date(2026, 11, 29, 23, 59, 59, 500_000_000, time.UTC) }
	team := map[string]string{"key_team": "eng-secret-team"}
	r7Spend(t, p, "1.25", team)
	rc := r7RC(team)
	rc.Model = "requested-alias"
	got := assertBudgetRefusalEnvelope(t, p.CheckHop(context.Background(), rc, "openai", "gpt-4o"), "org_budget_exceeded", true, "2026-11-30T00:00:00Z")
	assertNoTenantNames(t, got, "eng-secret-team", "requested-alias", "gpt-4o")
}

func TestBudgetRefusalEnvelopeConfigFileBudget(t *testing.T) {
	newPlugin := func() *Plugin {
		tracker := budgetpkg.NewTracker(config.BudgetsConfig{
			Enabled: true, DefaultPeriod: "weekly",
			Teams: map[string]config.BudgetLevelConfig{"eng-secret-team": {Limit: 0.000001, Hard: boolPtr(true), PerModel: map[string]float64{"gpt-4o": 0.000001}}},
		})
		p := New(tracker, testPricing(), true, nil)
		p.now = func() time.Time { return r7Now }
		return p
	}
	team := map[string]string{"key_team": "eng-secret-team"}
	// The node tracker reads the wall clock.
	reset := budgetResetAt("weekly", budgetpkg.PeriodStart("weekly", time.Now().UTC())).Format(time.RFC3339)

	t.Run("request", func(t *testing.T) {
		p := newPlugin()
		r7Spend(t, p, "1.00", team)
		res := p.ProcessRequest(context.Background(), r7RC(team))
		got := assertBudgetRefusalEnvelope(t, res.Error, "budget_exceeded", true, reset)
		assertNoTenantNames(t, got, "eng-secret-team", "gpt-4o")
	})
	t.Run("hop", func(t *testing.T) {
		p := newPlugin()
		r7Spend(t, p, "1.00", team)
		rc := r7RC(team)
		rc.Model = "requested-alias"
		got := assertBudgetRefusalEnvelope(t, p.CheckHop(context.Background(), rc, "openai", "gpt-4o"), "budget_exceeded", true, reset)
		assertNoTenantNames(t, got, "eng-secret-team", "requested-alias", "gpt-4o")
	})
}

func TestBudgetRefusalEnvelopeDailyCap(t *testing.T) {
	reset := time.Date(2026, 11, 30, 0, 0, 0, 0, time.UTC)
	admittedAt := reset.Add(-15*time.Second - time.Millisecond)
	a, e := ResolveAdmission(auth.Identity{OrgID: "org-a", KeyID: "key-a"}, capMoneyConfig(), time.Now().Add(time.Minute))
	if e != nil {
		t.Fatal(e)
	}
	a.period = admittedAt.Truncate(24 * time.Hour)
	p := New(nil, nil, false, nil)
	p.now = func() time.Time { return admittedAt }
	got := assertBudgetRefusalEnvelope(t, p.dailyCapBlock(a, "agent:worker"), "org_budget_exceeded", true, "2026-11-30T00:00:00Z")
	if got.error["metadata"] == nil {
		t.Error("error.metadata dropped from the cap refusal")
	}
	if got.retry != "" {
		t.Errorf("Retry-After = %q, want none on a budget block", got.retry)
	}
	assertNoTenantNames(t, got, "worker", "key-a", "org-a")
}

// A provider's 429 that says it refused is still a provider failure: the
// gateway never marks it as its own refusal.
func TestBudgetRefusalEnvelopeNotOnProviderErrors(t *testing.T) {
	for _, apiErr := range []*models.APIError{
		{Status: http.StatusTooManyRequests, Type: models.ErrTypeRateLimit, Code: "rate_limit_exceeded", Message: "The provider refused the request: budget exceeded", ProviderRejected: true, UpstreamStatus: 429},
		models.ErrUpstreamProvider(429, "refused: budget_exceeded"),
	} {
		got := writeBudgetBlock(t, apiErr)
		for _, field := range []string{"cause", "next", "refusal"} {
			if _, ok := got.error[field]; ok {
				t.Errorf("%s: error.%s = %v, want none on a provider error", apiErr.Code, field, got.error[field])
			}
		}
	}
}
