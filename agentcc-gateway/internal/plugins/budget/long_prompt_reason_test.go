package budget

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The refusal of a strict daily cap says when the higher price for long
// prompts raises the estimate, and gives no amount.
func TestDailyCapBlockSaysWhenThePriceIsForALongPrompt(t *testing.T) {
	const (
		start = "Budget exceeded for daily model-spend cap. Raise the limit in Gateway > Budgets or wait for the period to reset. " +
			"daily model-spend cap: the available daily budget cannot cover this request. The budget resets at 2026-11-30T00:00:00Z. "
		reason = "This request's estimated cost uses the model's higher price for long prompts: by our count, the prompt may be that long. "
		end    = "If this request is larger than the cap, reduce the request or raise the cap."
	)
	flat := models.PriceCard{Prompt: 2e-6, Completion: 4e-6, Source: models.PriceSourceCatalog}
	stepped := models.PriceCard{Prompt: 1e-6, Completion: 2e-6, Source: models.PriceSourceCatalog,
		Steps: &models.PriceSteps{List: []models.PriceStep{{MinPromptTokens: 1000, Card: flat}}}}
	long := `"` + strings.Repeat("word ", 1000) + `"`
	for _, tc := range []struct {
		name, content string
		card          models.PriceCard
		want          string
	}{
		{"long prompt", long, stepped, start + reason + end},
		{"short prompt", `"hi"`, stepped, start + end},
		{"no price for a long prompt", long, flat, start + end},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := capMoneyRequest(t, "org-a", "key-a", false)
			rc.Request.Messages[0].Content = json.RawMessage(tc.content)
			rc.Billing.EndpointSet = []models.EndpointRef{{Price: tc.card}}
			if err := QualifyCapChat(rc, nil, 0, 256); err != nil {
				t.Fatal(err)
			}
			a := RequestAdmission(rc)
			a.period = time.Date(2026, 11, 29, 0, 0, 0, 0, time.UTC)
			p := New(nil, nil, false, nil)
			p.now = func() time.Time { return a.period.Add(time.Hour) }
			if got := p.dailyCapBlock(a, "key_id:key-a").Message; got != tc.want {
				t.Errorf("message = %q\nwant      %q", got, tc.want)
			}
		})
	}
}

// With nothing left of the cap a shorter prompt is refused too, so the refusal
// does not name the price for long prompts.
func TestDailyCapBlockWithNothingLeftGivesNoReason(t *testing.T) {
	for name, tc := range map[string]struct {
		held float64 // of a cap of $0.005
		want bool
	}{"some left": {0.004, true}, "nothing left": {0.005, false}} {
		t.Run(name, func(t *testing.T) {
			p := capMoneyPlugin(t)
			reserve := func(card models.PriceCard) *models.APIError {
				rc := capMoneyRequest(t, "org-a", "key-a", false)
				card.Source = models.PriceSourceCatalog
				rc.Billing.EndpointSet = []models.EndpointRef{{Price: card}}
				if err := QualifyCapChat(rc, nil, 0, 256); err != nil {
					t.Fatal(err)
				}
				return p.reserveCaps(context.Background(), rc)
			}
			if err := reserve(models.PriceCard{Request: tc.held}); err != nil {
				t.Fatal(err)
			}
			err := reserve(models.PriceCard{Request: 0.0005, Steps: &models.PriceSteps{List: []models.PriceStep{
				{MinPromptTokens: 1, Card: models.PriceCard{Request: 0.002}}}}})
			if err == nil || err.Code != "org_budget_exceeded" {
				t.Fatalf("refusal = %v, want org_budget_exceeded", err)
			}
			if got := strings.Contains(err.Message, billing.LongPromptReason); got != tc.want {
				t.Errorf("names the price for long prompts: %t, want %t: %s", got, tc.want, err.Message)
			}
		})
	}
}

// A move holds the dearest of the call's models, and the reason is that
// model's, whichever model the call moves to.
func TestHoldAttemptGivesTheReasonOfTheModelItHolds(t *testing.T) {
	prices := priceList(map[string]float64{"long": 0.6, "flat": 0.6, "cheap": 0.1, "cheap for now": 0.1})
	for first, tc := range map[string]struct {
		next string
		want bool
	}{"long": {"cheap", true}, "flat": {"cheap for now", false}} {
		t.Run(first, func(t *testing.T) {
			cfg := keyBudget(&tenant.BudgetLevelConfig{Limit: 1, PerModel: map[string]float64{tc.next: 0.5}})
			cfg.AdmissionEstimate = true
			p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, cfg))
			p.SetAdmissionEstimator(func(ctx context.Context, rc *models.RequestContext, a Attempt) CallEstimate {
				e := prices(ctx, rc, a)
				e.LongPrompt = e.Model == "long" || e.Model == "cheap for now"
				return e
			})
			err := moveTo(p, admit(t, p, holdRulesRC(first)), tc.next)
			wantNoRetry(t, err, "worst-case cost $0.60 exceeds the $0.50 left")
			if got := strings.Contains(err.Message, billing.LongPromptReason); got != tc.want {
				t.Errorf("names the price for long prompts: %t, want %t: %s", got, tc.want, err.Message)
			}
		})
	}
}

// Two amounts that differ by a micro-dollar do not read the same, and an
// estimate over a limit held by another replica says so without one.
func TestEstimateBlockComparesTheAmounts(t *testing.T) {
	now := time.Now()
	for _, tc := range []struct {
		usd, left float64
		want      string
	}{
		{0.8, 0.5, "worst-case cost $0.80 exceeds the $0.50 left."},
		{0.500001, 0.5, "worst-case cost $0.500001 exceeds the $0.500000 left."},
		{0.8, -1, "worst-case cost $0.80 is more than what is left."},
	} {
		if got := trackerEstimateBlock("key 'ci'", "detail", tc.usd, tc.left, false, "monthly", now, now).Message; !strings.HasSuffix(got, tc.want) {
			t.Errorf("message %q, want it to end with %q", got, tc.want)
		}
	}
	if got, want := worstCaseMessage("org", "", 0.500001, 0.5), "worst-case cost $0.500001 exceeds the $0.500000 left"; !strings.HasSuffix(got, want) {
		t.Errorf("message %q, want it to end with %q", got, want)
	}
}

// A move to a fallback model gets the text of a new call.
func TestHoldAttemptSaysWhenThePriceIsForALongPrompt(t *testing.T) {
	prices := priceList(map[string]float64{"cheap": 0.1, "dear": 5, "dear for a long prompt": 5})
	estimate := func(ctx context.Context, rc *models.RequestContext, a Attempt) CallEstimate {
		e := prices(ctx, rc, a)
		e.LongPrompt = e.Model == "dear for a long prompt"
		return e
	}
	cfg := keyBudget(&tenant.BudgetLevelConfig{Limit: 1})
	cfg.AdmissionEstimate = true
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		p := build(cfg, estimate)
		rc := admit(t, p, holdRulesRC("cheap"))
		for model, long := range map[string]bool{"dear": false, "dear for a long prompt": true} {
			err := moveTo(p, rc, model)
			wantNoRetry(t, err, "worst-case cost $5.00 exceeds the $1.00 left. ")
			if err != nil && (strings.Contains(err.Message, billing.LongPromptReason) != long || err.Cause != estimateRefusalCause) {
				t.Errorf("%s: message %q, cause %q", model, err.Message, err.Cause)
			}
		}
	})
}
