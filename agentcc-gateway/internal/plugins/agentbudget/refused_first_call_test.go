package agentbudget

import (
	"fmt"
	"net/http"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// onEachStore runs f with a run budget in Redis and with one in memory.
func onEachStore(t *testing.T, f func(t *testing.T, p *Plugin)) {
	t.Run("redis", func(t *testing.T) {
		store, _, _ := testStore(t)
		f(t, testPlugin(store, cardFee10k, nil))
	})
	t.Run("memory", func(t *testing.T) { f(t, testPlugin(nil, cardFee10k, nil)) })
}

func scopeState(t *testing.T, p *Plugin, scope string) redisstate.AgentBudgetState {
	t.Helper()
	st, err := p.runScopes().Peek(bg, testOrg, scope)
	if err != nil {
		t.Fatal(err)
	}
	return st
}

func wantExhausted(t *testing.T, err *models.APIError) {
	t.Helper()
	wantRefusal(t, err, http.StatusPaymentRequired, CodeBudgetExhausted, models.LimitSourceAgentBudget)
}

// The budget of a refused first call is the budget of its run: a call that only
// names the run is held to it.
func TestTheBudgetOfARefusedFirstCallHoldsForTheRun(t *testing.T) {
	store, _, _ := testStore(t)
	p := testPlugin(store, cardFee10k, nil)
	wantExhausted(t, admit(p, inRun(call(t, 0), "run", 0.005), nil))
	wantExhausted(t, admit(p, inRun(call(t, 0), "run", -1), nil))
	if st := scopeState(t, p, "run"); st.LimitMicros != 5_000 || st.SpentMicros != 0 || st.HeldMicros != 0 {
		t.Fatalf("run %+v, want the limit of the first call and nothing else", st)
	}
	// A call that fits is served, and closes the limit.
	cheap := testPlugin(store, models.PriceCard{Request: 0.002}, nil)
	if apiErr := admit(cheap, inRun(call(t, 0), "run", -1), nil); apiErr != nil {
		t.Fatalf("a call of $0.002 in a run of $0.005: %v", apiErr)
	}
	wantExhausted(t, admit(p, inRun(call(t, 0), "run", 0.05), nil))
	if st := scopeState(t, p, "run"); st.LimitMicros != 5_000 || st.HeldMicros != 2_000 {
		t.Fatalf("run %+v, want the first limit after a served call", st)
	}
}

// Until a call is let through, a new budget replaces the old one, higher or
// lower. After that a higher one is ignored.
func TestARefusedFirstCallCanBeSentAgainWithAHigherBudget(t *testing.T) {
	onEachStore(t, func(t *testing.T, p *Plugin) {
		for i, step := range []struct {
			sent    float64
			refused bool
			limit   int64
		}{{0.005, true, 5_000}, {0.002, true, 2_000}, {0.008, true, 8_000}, {0.05, false, 50_000}, {0.08, false, 50_000}, {0.03, false, 30_000}, {0.05, false, 30_000}} {
			rc := inRun(call(t, 0), "run", step.sent)
			if apiErr := admit(p, rc, nil); step.refused {
				wantExhausted(t, apiErr)
			} else if apiErr != nil {
				t.Fatalf("step %d sent %v: %v", i, step.sent, apiErr)
			}
			rc.RunFinalizers()
			if st := scopeState(t, p, "run"); st.LimitMicros != step.limit {
				t.Fatalf("step %d sent %v: limit %d, want %d", i, step.sent, st.LimitMicros, step.limit)
			}
		}
	})
}

// A call that a rule other than the budget refuses gives its run the budget too.
func TestABudgetHoldsWhateverRefusesTheFirstCall(t *testing.T) {
	onEachStore(t, func(t *testing.T, p *Plugin) {
		perCall := inRun(call(t, 0), "per-call", 1)
		perCall.Agent.MaxCostUSD = new(0.001)
		unpriced := inRun(call(t, 0), "unpriced", 1)
		unpriced.Model, unpriced.Request.Model = "other", "other"
		for code, rc := range map[string]*models.RequestContext{CodeCallCapExceeded: perCall, CodeCallCapUnenforceable: unpriced} {
			wantRefusal(t, admit(p, rc, nil), http.StatusPaymentRequired, code, models.LimitSourceCallCap)
			if st := scopeState(t, p, rc.Agent.BudgetScope); st.LimitMicros != 1_000_000 || !st.Open {
				t.Errorf("%s: run %+v, want its open limit of $1", code, st)
			}
		}
	})
}

// Two first calls at once, in every order of their steps. The call that is let
// through closes the limit with its own budget; a lower one that comes to the
// reserve afterwards still lowers it.
func TestTwoFirstCallsWithDifferentBudgets(t *testing.T) {
	orders := []string{"LlHh", "LHlh", "LHhl", "HLlh", "HLhl", "HhLl"} // capital: the hook, small: the reserve
	onEachStore(t, func(t *testing.T, p *Plugin) {
		for _, tc := range []struct {
			low, high      float64
			limit          int64 // when high comes to the reserve first
			lowServedFirst bool
		}{
			{0.005, 0.05, 50_000, false}, // low never fits: it does not come to the reserve
			{0.015, 0.05, 15_000, true},  // low fits as long as high holds nothing
		} {
			for _, order := range orders {
				scope := fmt.Sprint("run-", tc.low, order)
				low, high := inRun(call(t, 0), scope, tc.low), inRun(call(t, 0), scope, tc.high)
				got := map[*models.RequestContext]*models.APIError{}
				for _, step := range order {
					rc := map[bool]*models.RequestContext{true: low, false: high}[step == 'L' || step == 'l']
					if got[rc] != nil {
						continue
					}
					if step == 'L' || step == 'H' {
						got[rc] = p.CallCap(rc, nil)
					} else {
						got[rc] = p.ProcessRequest(bg, rc).Error
					}
				}
				st := scopeState(t, p, scope)
				lowFirst := tc.lowServedFirst && slices.Index([]byte(order), 'l') < slices.Index([]byte(order), 'h')
				if lowFirst {
					if got[low] != nil || st.LimitMicros != 15_000 || st.HeldMicros != 10_000 {
						t.Errorf("%s: low %v, run %+v, want low served in its own budget", scope, got[low], st)
					}
					wantExhausted(t, got[high])
					continue
				}
				if got[high] != nil || st.LimitMicros != tc.limit && !(order == "HhLl" && st.LimitMicros == 50_000) || st.HeldMicros != 10_000 {
					t.Errorf("%s: high %v, run %+v, want high served and limit %d", scope, got[high], st, tc.limit)
				}
				wantExhausted(t, got[low])
			}
		}
		for i := range 50 { // the same without a fixed order
			scope := fmt.Sprint("parallel-", i)
			low, high := inRun(call(t, 0), scope, 0.005), inRun(call(t, 0), scope, 0.05)
			var lowErr, highErr *models.APIError
			var wg sync.WaitGroup
			wg.Go(func() { lowErr = admit(p, low, nil) })
			wg.Go(func() { highErr = admit(p, high, nil) })
			wg.Wait()
			wantExhausted(t, lowErr)
			if st := scopeState(t, p, scope); highErr != nil || st.LimitMicros != 50_000 {
				t.Fatalf("%s: high %v, run %+v, want it served in its own budget", scope, highErr, st)
			}
		}
	})
}

// The hook keeps a budget only for a call that can run: a stopped run and a dry
// run write nothing, and a failing store answers as for a read.
func TestTheHookKeepsNoBudgetForAStoppedOrADryRun(t *testing.T) {
	store, rdb, prefix := testStore(t)
	p := testPlugin(store, cardFee10k, nil)
	if err := store.Stop(bg, testOrg, "stopped", "tool_call_blocked:shell", time.Minute); err != nil {
		t.Fatal(err)
	}
	wantRefusal(t, admit(p, inRun(call(t, 0), "stopped", 0.05), nil), http.StatusPaymentRequired, CodeRunStopped, models.LimitSourceRunStop)
	dry := func(sent float64) *models.RequestContext {
		rc := inRun(call(t, 0), "run", sent)
		rc.Flags.AdmissionDryRun = &models.AdmissionDryRun{}
		return rc
	}
	if apiErr := admit(p, dry(0.05), nil); apiErr != nil {
		t.Fatal(apiErr)
	}
	if keys := scanKeys(rdb, prefix); len(keys) != 1 {
		t.Fatalf("keys %v, want only the stop marker", keys)
	}
	// While the limit is open, a dry run answers with the budget it sends, as the call would.
	wantExhausted(t, admit(p, inRun(call(t, 0), "run", 0.005), nil))
	rc := dry(0.05)
	if apiErr := admit(p, rc, nil); apiErr != nil || *rc.Billing.CallCapUSD != 0.05 {
		t.Fatalf("dry run with $0.05: %v, cap %v", apiErr, deref(rc.Billing.CallCapUSD))
	}
	if st := scopeState(t, p, "run"); st.LimitMicros != 5_000 {
		t.Fatalf("a dry run changed the run: %+v", st)
	}

	down := redisstate.NewAgentBudgetStore(nil, "")
	wantRefusal(t, testPlugin(down, cardFee10k, nil).CallCap(inRun(call(t, 0), "run", 0.05), nil), http.StatusServiceUnavailable, CodeBudgetStateUnavailable, "")
	open := &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{FailMode: "open"}}
	if apiErr := testPlugin(down, cardFee10k, open).CallCap(inRun(call(t, 0), "run", 0.05), open); apiErr != nil {
		t.Fatalf("fail_mode open: %v", apiErr)
	}
}
