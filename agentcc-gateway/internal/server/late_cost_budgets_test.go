package server

import (
	"context"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/plugins/spendguard"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The budget of the organization, the budget of a run and the spend guard hold a stopped
// stream while it waits, and count it once, with what credits charge. So they do for a
// call that ends by a panic. Messages does not count in a run.
func TestStoppedStreamCountsOnEveryBudget(t *testing.T) {
	const holdMicros = 50_000
	for _, surface := range managedSurfaces {
		for name, tc := range map[string]struct {
			told  float64
			twice bool  // the settlement is sent twice
			late  error // the ledger settles it and answers this
			taken bool  // another gateway settles the call again
			panic bool  // a call without a stream, which panics when its answer is there
		}{
			"a panic":                     {panic: true},
			"its cost":                    {told: 0.002},
			"no cost":                     {},
			"its cost, sent twice":        {told: 0.002, twice: true},
			"its cost, answered too late": {told: 0.002, twice: true, late: billing.ErrUnavailable},
			"its cost, taken over":        {told: 0.002, taken: true},
		} {
			t.Run(surface+" "+name, func(t *testing.T) {
				prefix := fmt.Sprintf("test:latebudget:%d:", time.Now().UnixNano())
				client := r7AgentRedis(t, prefix)
				org := managedOptIn()
				org.Budgets = &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly", OrgLimit: 10, HardLimit: true}
				tenants := tenant.NewStore()
				tenants.Set("org-m", org)

				budget := budgetplugin.New(nil, nil, false, tenants)
				budget.SetRedisBudget(redisstate.NewBudgetStore(client, prefix))
				budget.SetAdmissionEstimator(func(context.Context, *models.RequestContext, budgetplugin.Attempt) budgetplugin.CallEstimate {
					return budgetplugin.CallEstimate{USD: holdMicros / 1e6, State: budgetplugin.Estimated}
				})
				runs := redisstate.NewAgentBudgetStore(client, prefix)
				run := agentbudget.New(agentbudget.Deps{Store: runs})
				estimate := func(*models.RequestContext) int64 { return holdMicros }
				guard := spendguard.New(spendguard.NewGuard(redisstate.NewSpendGuardStore(client, prefix), config.SpendGuardConfig{}), estimate)

				plugins := []pipeline.Plugin{budget, run, guard}
				if tc.panic {
					plugins = append(plugins, broken{priority: 1})
				}
				g := newManagedTestGatewayWith(t, org, managedGatewayOptions{extraPlugins: plugins})
				l := waitForCosts(t, g, "redis", []finalcost.Booker{budget, run, guard}...)
				g.ledger.SetMicros("org-m", auth.USDToMicros(5))
				l.told["gen-1"] = tc.told
				if tc.twice {
					l.sendSettlementTwice(tc.late)
				}
				store := &takenOver{Store: l.store}
				if tc.taken {
					l.askWith(store, g.srv.handlers.registry, budget, run, guard)
				}

				sum := func(pattern string) (total int64) {
					rdb := client.Redis()
					for _, key := range rdb.Keys(context.Background(), prefix+pattern).Val() {
						n, err := rdb.Get(context.Background(), key).Int64()
						if strings.HasSuffix(key, ":held") {
							n, err = rdb.HGet(context.Background(), key, "total").Int64()
						}
						if err != nil {
							t.Fatal(err)
						}
						total += n
					}
					return total
				}
				expect := func(when string, spent, held int64) {
					t.Helper()
					usd, _ := budget.LevelSpend("org-m", "org", "", "monthly")
					if got := auth.USDToMicros(usd); got != spent {
						t.Errorf("%s: the organization's budget counts %d, want %d", when, got, spent)
					}
					if got := sum("org-m:org:*:held"); got != held {
						t.Errorf("%s: the organization's budget holds %d, want %d", when, got, held)
					}
					if got := sum("sg:{org-m}:d:*"); got != spent+held {
						t.Errorf("%s: the spend guard counts %d, want %d", when, got, spent+held)
					}
					state, err := runs.Peek(context.Background(), "org-m", "run-1")
					if surface != managedSurfaces[0] {
						spent, held = 0, 0
					}
					if err != nil || state.SpentMicros != spent || (state.HeldMicros > 0) != (held > 0) {
						t.Errorf("%s: the run %+v, %v; want %d spent, and held %v", when, state, err, spent, held > 0)
					}
				}

				var headers map[string]string
				if surface == managedSurfaces[0] {
					headers = map[string]string{"x-agentcc-budget-scope": "run-1", "x-agentcc-budget-usd": "5"}
				}
				if tc.panic {
					answer := markedAnswer(false)
					l.upstream(false, &answer)
					g.send(surface, markBody(surface, false), headers)
				} else {
					stopStreamWith(g, surface, limitModel, 32_000, "gen-1", "gen-1", headers)
				}
				expect("while it waits", 0, holdMicros)
				for range 5 {
					if l.after(20 * time.Second); store.ends == 1 {
						l.askWith(store, g.srv.handlers.registry, budget, run, guard) // the other gateway's worker
					}
				}
				if tc.taken && store.ends != 2 {
					t.Fatalf("the call was settled %d times, want 2", store.ends)
				}
				charged := int64(2_100)
				if tc.panic {
					charged = 105
				} else if tc.told == 0 {
					charged = holdAt(4_096)
				}
				l.expect(t, "at the end", charged, false)
				expect("at the end", charged, 0)
				l.after(time.Hour)
				expect("an hour later", charged, 0)
			})
		}
	}
}
