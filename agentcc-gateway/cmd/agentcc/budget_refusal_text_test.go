package main

import (
	"context"
	"fmt"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
	"github.com/futureagi/agentcc-gateway/internal/billing/mediabound"
	"regexp"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A budget with money left that refuses a call for its estimate says so: the
// estimate, what is left, the price for long prompts when that is the reason,
// and max_tokens only when a lower one can fit.
func TestBudgetRefusalsOnTheEstimateSayWhy(t *testing.T) {
	const (
		reason = " This request's estimated cost uses the model's higher price for long prompts: by our count, the prompt may be that long."
		cause  = "The gateway did not send this request because its estimated cost is more than what is left of a spending budget that covers it."
	)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	store := liveStore(t, ctx, map[string]string{
		"acme/long": `"prompt":"0.00004","completion":"0.0002","overrides":[{"min_prompt_tokens":272000,"prompt":"0.00008","completion":"0.0003"}]`,
		"acme/flat": `"prompt":"0.00008","completion":"0.0003"`,
	})
	var mdb atomic.Pointer[modeldb.ModelDB]
	modeldb.NewCatalogue(&mdb, nil).SetManaged(store.Load().ModelInfos())
	d, caps := ownKeyGateway(t, ctx, store, &mdb)
	cost := costplugin.New(true, mdb.Load, nil, nil)
	cost.SetPricer(costplugin.NewPricer(mdb.Load, func() models.PriceLookup { return d.handlers.Deps().Prices }))
	estimate := orgAdmissionEstimator(d.handlers.Deps().Prices, cost.AdmissionPrice, nil, 0, 4096, nil)

	stamp := regexp.MustCompile(`\d{4}-\d\d-\d\dT00:00:00Z`)
	long := `"` + strings.Repeat("word ", 230000) + `"`
	for _, tc := range []struct {
		name, model, content string
		limit                float64
		reason               string
		lowerTokens          bool // one output token fits the limit
	}{
		{"long prompt", "acme/long", long, 15, reason, false},
		{"no price for a long prompt", "acme/flat", long, 15, "", false},
		{"short prompt", "acme/long", `"hello"`, 0.03, "", true},
	} {
		calls := 0
		call := func() *models.RequestContext {
			rc := ownKeyCall(tc.model)
			calls++
			rc.RequestID = fmt.Sprint(tc.name, calls)
			rc.Request.Messages[0].Content = []byte(tc.content)
			rc.Metadata[tenant.MetadataKeyOrgID], rc.Metadata["auth_key_name"] = "org", "ci"
			return rc
		}
		run := func(plugin *agentbudget.Plugin, rc *models.RequestContext) *models.APIError {
			if refusal := plugin.CallCap(rc, nil); refusal != nil {
				return refusal
			}
			return plugin.ProcessRequest(ctx, rc).Error
		}
		e := estimate(ctx, call(), budgetplugin.Attempt{Provider: "openrouter", FullOutput: true})
		if e.State != budgetplugin.Estimated || e.USD <= tc.limit || e.LongPrompt != (tc.reason != "") {
			t.Fatalf("%s: estimate %+v against a limit of $%g", tc.name, e, tc.limit)
		}
		usd, limit := fmt.Sprintf("$%.2f", e.USD), fmt.Sprintf("$%.2f", tc.limit)
		// The limit of a call and of a run counts the most that the call can cost.
		sent, facts := call(), ownKeyFacts(nil, "", "")
		priced := cost.AdmissionPrice(sent, models.AttemptPrimary, "openrouter", tc.model)
		most, _, _ := admission.SureBound(sent.Request, admission.Hop{Cards: []models.PriceCard{priced.Card}, Tiered: priced.Tiered,
			Row: mediabound.ModelRow{ID: facts.ID, ContextLength: facts.Context}, Context: facts.Context})
		exactly, exactLimit := fmt.Sprintf("$%.6f", billing.MicrosToUSD(most(1000))), fmt.Sprintf("$%.6f", tc.limit)
		advice, budgetAdvice := "Choose a cheaper model or raise the cap.", "Raise the budget or choose a cheaper model."
		if tc.lowerTokens {
			advice, budgetAdvice = "Lower max_tokens, choose a cheaper model or raise the cap.", "Raise the budget, lower max_tokens or choose a cheaper model."
		}
		for _, row := range []struct {
			name   string
			refuse func(t *testing.T) *models.APIError
			status int
			code   string
			cause  string
			want   string
		}{
			{"config file budget", func(*testing.T) *models.APIError {
				p := budgetplugin.New(budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, Keys: map[string]config.BudgetLevelConfig{"ci": {Limit: tc.limit}}}),
					budgetplugin.NewPricingLookup(nil), true, tenant.NewStore())
				p.SetAdmissionEstimator(estimate)
				return p.ProcessRequest(ctx, call()).Error
			}, 429, "budget_exceeded", cause,
				"Budget exceeded for key 'ci'. Raise the limit in Gateway > Budgets or wait for the period to reset. " +
					"budget exceeded: key 'ci' has spent $0.00 of " + limit + " monthly limit; this request's worst-case cost " + usd + " exceeds the " + limit + " left." + tc.reason},
			{"organization budget", func(*testing.T) *models.APIError {
				orgs := tenant.NewStore()
				orgs.Set("org", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly",
					OrgLimit: tc.limit, HardLimit: true, AdmissionEstimate: true}})
				p := budgetplugin.New(nil, budgetplugin.NewPricingLookup(nil), false, orgs)
				p.SetAdmissionEstimator(estimate)
				return p.ProcessRequest(ctx, call()).Error
			}, 429, "org_budget_exceeded", cause,
				"Budget exceeded for org. Raise the limit in Gateway > Budgets or wait for the period to reset. " +
					"org budget: this request's worst-case cost " + usd + " exceeds the " + limit + " left." + tc.reason + " The budget resets at <reset>."},
			{"per-call cap", func(*testing.T) *models.APIError {
				rc := call()
				rc.Agent.MaxCostUSD = &tc.limit
				return run(caps, rc)
			}, 402, "agent_call_cap_exceeded", "",
				"This call's worst-case cost (" + exactly + ") is over its per-call cap (" + exactLimit + "). " + advice + tc.reason},
			{"budget of a call without a run", func(*testing.T) *models.APIError {
				rc := call()
				rc.Agent.BudgetUSD = &tc.limit
				return run(caps, rc)
			}, 402, "agent_budget_exhausted", "",
				"This call's budget (x-agentcc-budget-usd, " + exactLimit + "; it sent no run id, so the budget covers this call alone) " +
					"does not cover its worst-case cost (" + exactly + "). " + budgetAdvice + tc.reason},
			{"run budget", func(t *testing.T) *models.APIError {
				d.redis = r7AgentTestRedis(t, fmt.Sprintf("test:refusal-text:%d:", time.Now().UnixNano()))
				if err := initAgentBudget(d); err != nil {
					t.Fatal(err)
				}
				rc := call()
				rc.Agent.RunID, rc.Agent.BudgetUSD = strings.ReplaceAll(tc.name, " ", "-"), &tc.limit
				rerun := d.plugins[len(d.plugins)-1].(*agentbudget.Plugin)
				rerun.UseModelFacts(ownKeyFacts)
				return run(rerun, rc)
			}, 402, "agent_budget_exhausted", "",
				"The run budget for " + strings.ReplaceAll(tc.name, " ", "-") + " has " + exactLimit + " left, which does not cover this call's worst-case cost (" + exactly + "). " +
					"Raise the run's budget or start a new run." + tc.reason},
		} {
			t.Run(tc.name+"/"+row.name, func(t *testing.T) {
				err := row.refuse(t)
				if err == nil {
					t.Fatal("the call was served")
				}
				if err.Status != row.status || err.Code != row.code {
					t.Errorf("%d %s, want %d %s", err.Status, err.Code, row.status, row.code)
				}
				if got := stamp.ReplaceAllString(err.Message, "<reset>"); got != row.want {
					t.Errorf("message = %q\nwant      %q", got, row.want)
				}
				if row.cause != "" && err.Cause != row.cause {
					t.Errorf("cause = %q, want %q", err.Cause, row.cause)
				}
			})
		}
	}
}
