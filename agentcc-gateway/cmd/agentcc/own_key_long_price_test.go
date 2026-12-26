package main

import (
	"context"
	"fmt"
	"math"
	"sort"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// On an own key, a budget takes the provider's price for a long prompt when the
// gateway's own count of the prompt reaches that size, and not before: a call that
// fits its limit at the normal price is served. The maximum of a call and the
// budget of a run count the most that the prompt can be.
func TestOwnKeyLimitsTakeTheLongPriceByTheGatewaysCount(t *testing.T) {
	const model, long = "acme/long", 272000
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	store := liveStore(t, ctx, map[string]string{model: `"prompt":"0.00004","completion":"0.0002","overrides":[{"min_prompt_tokens":272000,"prompt":"0.00008","completion":"0.0003"}]`})
	var mdb atomic.Pointer[modeldb.ModelDB]
	modeldb.NewCatalogue(&mdb, nil).SetManaged(store.Load().ModelInfos())
	d, caps := ownKeyGateway(t, ctx, store, &mdb)
	cost := costplugin.New(true, mdb.Load, nil, nil)
	cost.SetPricer(costplugin.NewPricer(mdb.Load, func() models.PriceLookup { return d.handlers.Deps().Prices }))
	estimate := orgAdmissionEstimator(d.handlers.Deps().Prices, cost.AdmissionPrice, nil, 0, 4096, nil)

	words := func(n int) string { return `"` + strings.Repeat("word ", n) + `"` }
	count := func(content string) int {
		return billing.EstimateInputTokens(&models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: []byte(content)}}})
	}
	above := sort.Search(300000, func(n int) bool { return count(words(n)) > long })
	for _, tc := range []struct {
		name, content string
		limit         float64
		in, out       float64 // the price of the estimate
		served        bool
		servedByCap   bool
	}{
		{"150,000 words", words(150000), 10, 0.00004, 0.0002, true, false},
		{"one word below the long price", words(above - 1), 15, 0.00004, 0.0002, true, false},
		{"above it", words(above), 15, 0.00008, 0.0003, false, false},
		{"a picture in a short prompt", `[{"type":"text","text":"hello"},{"type":"image_url","image_url":{"url":"https://example.test/a.png"}}]`, 0.3, 0.00004, 0.0002, true, false},
		{"a short prompt", `"hello"`, 0.3, 0.00004, 0.0002, true, true},
	} {
		content := tc.content
		calls := 0
		call := func() *models.RequestContext {
			rc := ownKeyCall(model)
			calls++
			rc.RequestID = fmt.Sprint("call-", calls)
			rc.Request.Messages[0].Content = []byte(content)
			rc.Metadata[tenant.MetadataKeyOrgID], rc.Metadata["auth_key_name"] = "org", "ci"
			return rc
		}
		orgBudget := func(limit float64, admissionEstimate bool) *budgetplugin.Plugin {
			orgs := tenant.NewStore()
			orgs.Set("org", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly",
				OrgLimit: limit, HardLimit: true, AdmissionEstimate: admissionEstimate}})
			p := budgetplugin.New(nil, budgetplugin.NewPricingLookup(nil), false, orgs)
			p.SetAdmissionEstimator(estimate)
			return p
		}
		run := func(plugin *agentbudget.Plugin, rc *models.RequestContext) *models.APIError {
			if refusal := plugin.CallCap(rc, nil); refusal != nil {
				return refusal
			}
			return plugin.ProcessRequest(ctx, rc).Error
		}
		for name, refusal := range map[string]func(t *testing.T) *models.APIError{
			// A budget without admission_estimate holds the calls in flight, so
			// a second one beside the first meets twice the limit.
			"organization budget": func(t *testing.T) *models.APIError {
				p := orgBudget(2*tc.limit, false)
				if err := p.ProcessRequest(ctx, call()).Error; err != nil {
					return err
				}
				return p.ProcessRequest(ctx, call()).Error
			},
			"admission_estimate": func(t *testing.T) *models.APIError {
				return orgBudget(tc.limit, true).ProcessRequest(ctx, call()).Error
			},
			"config file budget": func(t *testing.T) *models.APIError {
				p := budgetplugin.New(budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, Keys: map[string]config.BudgetLevelConfig{"ci": {Limit: tc.limit}}}),
					budgetplugin.NewPricingLookup(nil), true, tenant.NewStore())
				p.SetAdmissionEstimator(estimate)
				return p.ProcessRequest(ctx, call()).Error
			},
			"per-call cap": func(t *testing.T) *models.APIError {
				rc := call()
				rc.Agent.MaxCostUSD = &tc.limit
				err := run(caps, rc)
				if err == nil && *rc.Request.MaxTokens != 1000 {
					t.Errorf("served with %d output tokens, want the 1000 asked for", *rc.Request.MaxTokens)
				}
				return err
			},
			"run budget": func(t *testing.T) *models.APIError {
				d.redis = r7AgentTestRedis(t, fmt.Sprintf("test:own-key-long:%d:", time.Now().UnixNano()))
				if err := initAgentBudget(d); err != nil {
					t.Fatal(err)
				}
				rerun := d.plugins[len(d.plugins)-1].(*agentbudget.Plugin)
				rerun.UseModelFacts(ownKeyFacts)
				rc := call()
				rc.Agent.RunID, rc.Agent.BudgetUSD = fmt.Sprint("run-", time.Now().UnixNano()), &tc.limit
				err := run(rerun, rc)
				if err == nil && *rc.Request.MaxTokens != 1000 {
					t.Errorf("served with %d output tokens, want the 1000 asked for", *rc.Request.MaxTokens)
				}
				return err
			},
		} {
			t.Run(tc.name+"/"+name, func(t *testing.T) {
				served := tc.served
				if name == "per-call cap" || name == "run budget" {
					served = tc.servedByCap
				}
				if err := refusal(t); (err == nil) != served {
					t.Errorf("refusal = %v, want served = %t", err, served)
				}
			})
		}
		want := float64(count(content))*tc.in + 1000*tc.out
		if e := estimate(ctx, call(), budgetplugin.Attempt{Provider: "openrouter"}); e.State != budgetplugin.Estimated || math.Abs(e.USD-want) > 1e-5 {
			t.Errorf("%s: estimate %+v, want $%g", tc.name, e, want)
		}
	}
}
