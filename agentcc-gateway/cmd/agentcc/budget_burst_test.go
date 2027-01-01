package main

import (
	"context"
	"fmt"
	"math"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/toolview"
)

const burstKey = "key_burst"

// burstPlugin is the budget plugin with the estimator main wires, for an org
// whose key burstKey has a hard limit.
func burstPlugin(limit float64, strict bool) *budgetplugin.Plugin {
	tenants := tenant.NewStore()
	tenants.Set("org", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{
		Enabled: true, DefaultPeriod: "monthly", AdmissionEstimate: strict,
		Keys: map[string]*tenant.BudgetLevelConfig{burstKey: {Limit: limit, Action: tenant.BudgetActionBlock}},
	}})
	p := budgetplugin.New(nil, budgetplugin.NewPricingLookup(nil), false, tenants)
	p.SetAdmissionEstimator(realEstimatorReserving(nil, 4096))
	return p
}

const burstModel = "claude-sonnet-4-5"

// burstFormats is a call with an output limit of 32,000 in each format that is
// sent to its provider as it came.
var burstFormats = map[string]func() *models.RequestContext{
	"messages": func() *models.RequestContext {
		return nativeRC(burstModel, "anthropic", "anthropic_messages", toolview.Anthropic([]byte(
			`{"model":"`+burstModel+`","max_tokens":32000,"messages":[{"role":"user","content":"hi"}]}`)))
	},
	"responses": func() *models.RequestContext {
		return nativeRC(burstModel, "anthropic", "responses", toolview.Responses([]byte(
			`{"model":"`+burstModel+`","max_output_tokens":32000,"input":"hi"}`)))
	},
	"gemini": func() *models.RequestContext {
		return nativeRC(burstModel, "anthropic", "genai_generate", toolview.Gemini([]byte(
			`{"contents":[{"role":"user","parts":[{"text":"hi"}]}],"generationConfig":{"maxOutputTokens":32000}}`), burstModel, false))
	},
}

// burst sends n calls at once, none of which ends, and counts those admitted.
func burst(t *testing.T, p *budgetplugin.Plugin, n int, call func() *models.RequestContext) int {
	t.Helper()
	var admitted atomic.Int64
	var wg sync.WaitGroup
	for range n {
		rc := call()
		rc.Metadata["auth_key_id"] = burstKey
		t.Cleanup(rc.RunFinalizers)
		wg.Go(func() {
			res := p.ProcessRequest(context.Background(), rc)
			switch {
			case res.Error == nil:
				admitted.Add(1)
			case res.Error.Status != 429 && res.Error.Status != 402:
				t.Errorf("refused with %d %s: %s", res.Error.Status, res.Error.Code, res.Error.Message)
			}
		})
	}
	wg.Wait()
	return int(admitted.Load())
}

// Calls that name a high output limit run side by side on a small budget.
func TestParallelCallsWithAHighOutputLimitAreAdmitted(t *testing.T) {
	for name, call := range burstFormats {
		t.Run(name, func(t *testing.T) {
			if got := burst(t, burstPlugin(5, false), 32, call); got != 32 {
				t.Errorf("admitted %d of 32 calls on an unspent $5 limit", got)
			}
		})
	}
}

// Strict admission counts each call at the output it may use.
func TestStrictAdmissionCountsTheWholeOutputLimit(t *testing.T) {
	for name, call := range burstFormats {
		t.Run(name, func(t *testing.T) {
			each := realEstimatorReserving(nil, 4096)(context.Background(), call(), budgetplugin.Attempt{Provider: "anthropic", FullOutput: true})
			if each.USD < 0.48 {
				t.Fatalf("a call with 32,000 output tokens at $15 a million is estimated at %+v", each)
			}
			if got, want := burst(t, burstPlugin(5, true), 32, call), int(math.Floor(5/each.USD)); got != want {
				t.Errorf("admitted %d calls of $%.4f on a $5 limit, want %d", got, each.USD, want)
			}
		})
	}
}

// One long call does not keep the others out, neither after a start that
// restored the period's spend nor in a period with no spend yet.
func TestOneLongCallLeavesRoomForOthers(t *testing.T) {
	for name, call := range burstFormats {
		for _, spent := range []float64{0, 3} {
			t.Run(fmt.Sprintf("%s, $%v spent", name, spent), func(t *testing.T) {
				p := burstPlugin(5, false)
				if spent > 0 {
					now := time.Now().UTC()
					if !p.SeedOrgFromSummary("org", &tenant.SpendSummary{
						Period: "monthly", PeriodStart: budgetpkg.PeriodStart("monthly", now).Format(time.RFC3339),
						Orgs: map[string]tenant.OrgSpendSummary{"org": {TotalSpend: spent, PerKey: map[string]float64{burstKey: spent}}},
					}) {
						t.Fatal("the spend was not restored")
					}
				}
				if burst(t, p, 1, call) != 1 {
					t.Fatal("the long call was refused")
				}
				if got := burst(t, p, 10, call); got != 10 {
					t.Errorf("admitted %d of 10 calls beside it", got)
				}
			})
		}
	}
}

// A burst stops at the limit: what it holds never passes what is left.
func TestABurstStopsAtTheLimit(t *testing.T) {
	for name, call := range burstFormats {
		t.Run(name, func(t *testing.T) {
			each := realEstimator(nil)(call()).USD
			got := burst(t, burstPlugin(1, false), 200, call)
			if want := int(math.Floor(1 / each)); got != want {
				t.Errorf("admitted %d calls that hold $%.4f each on a $1 limit, want %d", got, each, want)
			}
		})
	}
}

// A budget in the config file counts a call that names no output limit at the
// gateway's default for such calls, not at the longest answer of its model, and one
// that names a limit at all of it. A fallback is counted the same way.
func TestAConfigFileBudgetServesACallWithoutAnOutputLimit(t *testing.T) {
	const model, limit = "gpt-5", 0.5 // its longest answer costs more than a dollar
	plugin := func(perModel map[string]float64) *budgetplugin.Plugin {
		p := budgetplugin.New(budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, Org: &config.BudgetLevelConfig{Limit: limit, Period: "daily", PerModel: perModel}}),
			budgetplugin.NewPricingLookup(nil), true, tenant.NewStore())
		p.SetAdmissionEstimator(realEstimatorReserving(nil, 4096))
		return p
	}
	call := func(model string, named int) func() *models.RequestContext {
		return func() *models.RequestContext {
			rc := estimateRC(model, "openai", models.BillingModeBYOK, "chat")
			if rc.Request.MaxTokens = nil; named > 0 {
				rc.Request.MaxCompletionTokens = &named
			}
			return rc
		}
	}
	for _, tc := range []struct{ named, calls, want int }{{0, 1, 1}, {0, 10, 10}, {500, 10, 10}, {100_000, 1, 0}} {
		if got := burst(t, plugin(nil), tc.calls, call(model, tc.named)); got != tc.want {
			t.Errorf("max_completion_tokens %d: admitted %d of %d calls, want %d", tc.named, got, tc.calls, tc.want)
		}
	}
	for _, perModel := range []float64{limit, 0.03} { // above and below the cost of 4,096 tokens
		for _, named := range []int{0, 9000} {
			p, rc := plugin(map[string]float64{model: perModel}), call("gpt-4o-mini", named)()
			t.Cleanup(rc.RunFinalizers)
			if refusal := p.ProcessRequest(context.Background(), rc).Error; refusal != nil {
				t.Fatalf("refused: %s", refusal.Message)
			}
			if refusal := p.CheckHop(context.Background(), rc, "openai", model); refusal != nil {
				t.Errorf("max_completion_tokens %d: the fallback to %s with a limit of $%v was refused: %s", named, model, perModel, refusal.Message)
			}
		}
	}
}

// Calls whose body cannot be read hold the default, so they too run side by
// side and stop at the limit.
func TestUnreadableBodiesHoldTheDefault(t *testing.T) {
	broken := func() *models.RequestContext {
		return nativeRC(burstModel, "anthropic", "anthropic_messages", toolview.Anthropic([]byte(strings.Repeat("[", 10))))
	}
	if got := burst(t, burstPlugin(1, false), 40, broken); got != 10 {
		t.Errorf("admitted %d calls of $0.10 on a $1 limit, want 10", got)
	}
}
