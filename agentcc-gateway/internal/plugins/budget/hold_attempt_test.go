package budget

import (
	"context"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// priceList estimates a call at its model's price; a model not listed has none.
func priceList(prices map[string]float64) Estimator {
	return func(_ context.Context, rc *models.RequestContext, a Attempt) CallEstimate {
		model := a.Model
		if model == "" {
			model = rc.Model
		}
		usd, ok := prices[model]
		if !ok {
			return CallEstimate{State: Unpriced, Model: model}
		}
		return CallEstimate{State: Estimated, USD: usd, Model: model}
	}
}

// onEachLedger runs a test on a replica that keeps its holds in memory and on
// one that shares them in Redis.
func onEachLedger(t *testing.T, run func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin)) {
	build := func(cfg *tenant.BudgetsConfig, estimate Estimator) *Plugin {
		p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, cfg))
		p.SetAdmissionEstimator(estimate)
		return p
	}
	t.Run("memory", func(t *testing.T) { run(t, build) })
	t.Run("redis", func(t *testing.T) {
		client := crossReplicaRedisClient(t)
		run(t, func(cfg *tenant.BudgetsConfig, estimate Estimator) *Plugin {
			p := build(cfg, estimate)
			p.SetRedisBudget(redisstate.NewBudgetStore(client, crossReplicaPrefix(t, client)))
			return p
		})
	})
}

// moveTo sends rc's next attempt to model on another provider, booked under
// that model as a fallback hop is.
func moveTo(p *Plugin, rc *models.RequestContext, model string) *models.APIError {
	rc.RoutedModel = model
	return p.HoldAttempt(context.Background(), rc, models.AttemptModelFallback, "other", model)
}

func wantHeld(t *testing.T, p *Plugin, total float64, perModel map[string]float64) {
	t.Helper()
	held, byModel := p.getOrgHierarchy(holdRulesOrg).getOrCreateCounter("key", holdRulesKey).currentHeld("daily", p.clock())
	if held != models.SpendMicros(total) {
		t.Errorf("held %d micros, want $%v", held, total)
	}
	for model, want := range perModel {
		if byModel[model] != models.SpendMicros(want) {
			t.Errorf("held %d micros for %s, want $%v", byModel[model], model, want)
		}
	}
}

// A fallback to a dearer model waits for room as a new call does, and a call
// refused there keeps what it held.
func TestHoldAttemptRaisesTheHoldForADearerModel(t *testing.T) {
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		p := build(keyBudget(&tenant.BudgetLevelConfig{Limit: 1}), priceList(map[string]float64{"cheap": 0.1, "dear": 0.6}))
		first, second := admit(t, p, holdRulesRC("cheap")), admit(t, p, holdRulesRC("cheap"))
		if err := moveTo(p, first, "dear"); err != nil {
			t.Fatalf("the first move was refused: %s", err.Message)
		}
		wantHeld(t, p, 0.7, nil)
		err := moveTo(p, second, "dear")
		if err == nil {
			t.Fatal("0.6 + 0.6 fitted a $1 limit")
		}
		wantRetry(t, err)
		wantHeld(t, p, 0.7, nil)

		settle(p, first, "0.2")
		if err := moveTo(p, second, "dear"); err != nil {
			t.Fatalf("refused with the first call ended: %s", err.Message)
		}
		wantHeld(t, p, 0.6, nil)
		second.RunFinalizers()
		wantHeld(t, p, 0, nil)
		// Nothing is left behind in the shared ledger either: $0.2 spent.
		admit(t, p, holdRulesRC("dear")).RunFinalizers()
		for range 8 {
			admit(t, p, holdRulesRC("cheap"))
		}
		wantRetry(t, refuse(t, p, holdRulesRC("cheap")))
	})
}

// A lone call is let past what is left, as at admission.
func TestHoldAttemptLetsALoneCallPass(t *testing.T) {
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		p := build(keyBudget(&tenant.BudgetLevelConfig{Limit: 1}), priceList(map[string]float64{"cheap": 0.1, "dear": 5}))
		rc := admit(t, p, holdRulesRC("cheap"))
		if err := moveTo(p, rc, "dear"); err != nil {
			t.Fatalf("refused with nothing else held: %s", err.Message)
		}
	})
}

func TestHoldAttemptOfARetryOrACheaperModelChangesNothing(t *testing.T) {
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		var estimates atomic.Int64
		prices := priceList(map[string]float64{"cheap": 0.1, "dear": 0.6})
		p := build(keyBudget(&tenant.BudgetLevelConfig{Limit: 1}), func(ctx context.Context, rc *models.RequestContext, a Attempt) CallEstimate {
			estimates.Add(1)
			return prices(ctx, rc, a)
		})
		rc := admit(t, p, holdRulesRC("dear"))
		for _, kind := range []models.AttemptKind{models.AttemptPrimary, models.AttemptRetry, models.AttemptRetry} {
			if err := p.HoldAttempt(context.Background(), rc, kind, rc.Provider, "dear"); err != nil {
				t.Fatalf("%s refused: %s", kind, err.Message)
			}
		}
		if n := estimates.Load(); n != 1 {
			t.Errorf("the request was read %d times for one target, want once", n)
		}
		wantHeld(t, p, 0.6, nil)
		if err := moveTo(p, rc, "cheap"); err != nil {
			t.Fatalf("a cheaper model was refused: %s", err.Message)
		}
		wantHeld(t, p, 0.6, nil)
	})
}

// The hold counts for the model the spend is booked under, at a level with a
// limit for each and at one that limits only the model fallen back to.
func TestHoldAttemptMovesThePerModelHold(t *testing.T) {
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		prices := priceList(map[string]float64{"a": 0.6, "b": 0.6})
		t.Run("a limit on each", func(t *testing.T) {
			p := build(keyBudget(&tenant.BudgetLevelConfig{PerModelAlone: true, PerModel: map[string]float64{"a": 1, "b": 1}}), prices)
			rc := admit(t, p, holdRulesRC("a"))
			wantHeld(t, p, 0.6, map[string]float64{"a": 0.6, "b": 0})
			if err := moveTo(p, rc, "b"); err != nil {
				t.Fatalf("refused: %s", err.Message)
			}
			wantHeld(t, p, 0.6, map[string]float64{"a": 0, "b": 0.6})
			admit(t, p, holdRulesRC("a")) // a has room again
			wantRetry(t, refuse(t, p, holdRulesRC("b")))
		})
		t.Run("a limit on the fallback only", func(t *testing.T) {
			p := build(keyBudget(&tenant.BudgetLevelConfig{PerModelAlone: true, PerModel: map[string]float64{"b": 1}}), prices)
			first, second := admit(t, p, holdRulesRC("a")), admit(t, p, holdRulesRC("a"))
			if err := moveTo(p, first, "b"); err != nil {
				t.Fatalf("refused: %s", err.Message)
			}
			if err := moveTo(p, second, "b"); err == nil {
				t.Error("0.6 + 0.6 fitted a $1 limit on b")
			}
			wantHeld(t, p, 0.6, map[string]float64{"b": 0.6})
		})
	})
}

// The same model on a dearer provider is judged at the model's own limit
// without what the call holds there already.
func TestHoldAttemptOfTheSameModelOnADearerProvider(t *testing.T) {
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		p := build(keyBudget(&tenant.BudgetLevelConfig{PerModelAlone: true, PerModel: map[string]float64{"m": 1}}), func(_ context.Context, rc *models.RequestContext, a Attempt) CallEstimate {
			return CallEstimate{State: Estimated, Model: "m", USD: map[string]float64{"acme": 0.3, "dear": 0.7}[a.Provider]}
		})
		first, second := admit(t, p, holdRulesRC("m")), admit(t, p, holdRulesRC("m"))
		move := func(rc *models.RequestContext) *models.APIError {
			return p.HoldAttempt(context.Background(), rc, models.AttemptFailover, "dear", "m")
		}
		if err := move(first); err != nil { // 0.3 + 0.7
			t.Fatalf("refused with $0.70 left beside the other call: %s", err.Message)
		}
		wantHeld(t, p, 1, map[string]float64{"m": 1})
		if err := move(second); err == nil {
			t.Error("0.7 + 0.7 fitted a $1 limit on the model")
		}
	})
}

// Calls to a model with no price run one at a time, and one that falls back to a
// model with a price keeps what it holds and is booked at its cost.
func TestHoldAttemptOfCallsAdmittedWithNoPrice(t *testing.T) {
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		p := build(keyBudget(&tenant.BudgetLevelConfig{Limit: 1}), priceList(map[string]float64{"priced": 0.25}))
		calls := make([]*models.RequestContext, 50)
		var wg sync.WaitGroup
		var admitted atomic.Pointer[models.RequestContext]
		var n atomic.Int64
		for i := range calls {
			calls[i] = holdRulesRC("in-house")
			wg.Go(func() {
				if res := p.ProcessRequest(context.Background(), calls[i]); res.Error == nil {
					admitted.Store(calls[i])
					n.Add(1)
				}
			})
		}
		wg.Wait()
		if n.Load() != 1 {
			t.Fatalf("%d calls with no price were admitted at once, want 1", n.Load())
		}
		wantHeld(t, p, 1, nil)
		rc := admitted.Load()
		if err := moveTo(p, rc, "priced"); err != nil {
			t.Fatalf("the move to a model with a price was refused: %s", err.Message)
		}
		wantHeld(t, p, 1, nil)
		settle(p, rc, "0.25")
		wantHeld(t, p, 0, nil)
		wantSpend(t, p, 0.25)
	})
}

// Replicas that share a ledger share the room for their fallbacks.
func TestHoldAttemptAcrossReplicas(t *testing.T) {
	replicas := sharedReplicas(t, 3, &tenant.BudgetLevelConfig{Limit: 1}, priceList(map[string]float64{"cheap": 0.01, "dear": 0.25}))
	calls := sharedBurst(t, replicas, 30, "cheap")
	if len(calls) != 30 {
		t.Fatalf("admitted %d of 30 cheap calls", len(calls))
	}
	var moved atomic.Int64
	var wg sync.WaitGroup
	for i, rc := range calls {
		// A call is held by the replica that admitted it.
		for _, p := range replicas {
			if _, ok := p.orgHolds.Load(rc); ok {
				wg.Go(func() {
					if moveTo(p, calls[i], "dear") == nil {
						moved.Add(1)
					}
				})
			}
		}
	}
	wg.Wait()
	// n moved and 30-n still at $0.01: n*0.25 + (30-n)*0.01 <= 1.
	if n := moved.Load(); n != 2 {
		t.Errorf("%d calls moved to the dearer model, want 2", n)
	}
}

// When a later level has no room, the levels already raised go back.
func TestHoldAttemptRefusedAtOneLevelChangesNone(t *testing.T) {
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		cfg := keyBudget(&tenant.BudgetLevelConfig{Limit: 1})
		cfg.OrgLimit, cfg.HardLimit = 10, true
		p := build(cfg, priceList(map[string]float64{"cheap": 0.3, "dear": 0.8}))
		first, second := admit(t, p, holdRulesRC("cheap")), admit(t, p, holdRulesRC("cheap"))
		if err := moveTo(p, first, "dear"); err == nil {
			t.Fatal("0.8 + 0.3 fitted the key's $1 limit")
		}
		wantHeld(t, p, 0.6, nil)
		org := p.getOrgHierarchy(holdRulesOrg).getOrCreateCounter("org", "")
		if held, _ := org.currentHeld("daily", p.clock()); held != 600_000 {
			t.Errorf("the org level holds %d micros, want 600000", held)
		}
		second.RunFinalizers()
		if err := moveTo(p, first, "dear"); err != nil {
			t.Errorf("refused with room at each level: %s", err.Message)
		}
	})
}

// Under strict admission a move is held to what it may cost in full, and one
// whose cost is not known is refused.
func TestHoldAttemptUnderStrictAdmission(t *testing.T) {
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		cfg := keyBudget(&tenant.BudgetLevelConfig{Limit: 1})
		cfg.AdmissionEstimate = true
		p := build(cfg, priceList(map[string]float64{"cheap": 0.1, "dear": 5}))
		rc := admit(t, p, holdRulesRC("cheap"))
		wantNoRetry(t, moveTo(p, rc, "dear"), "worst-case cost $5.00 exceeds the $1.00 left")
		if err := moveTo(p, rc, "in-house"); err == nil || err.Code != "budget_unenforceable" {
			t.Errorf("a model with no price: %+v, want budget_unenforceable", err)
		}
		wantHeld(t, p, 0.1, nil)
	})
}

// wantNoRetry checks that a refusal says detail and asks for no retry: no call
// in flight gives back what the move needs.
func wantNoRetry(t *testing.T, err *models.APIError, detail string) {
	t.Helper()
	if err == nil {
		t.Fatal("the move was not refused")
	}
	if err.Status != 429 || err.Code != "org_budget_exceeded" || err.Type != models.ErrTypeInsufficientQuota || err.RetryAfterSec != 0 {
		t.Errorf("got %d %s/%s Retry-After %d, want 429 org_budget_exceeded with no Retry-After", err.Status, err.Type, err.Code, err.RetryAfterSec)
	}
	if !strings.Contains(err.Message, detail) {
		t.Errorf("message %q, want %q in it", err.Message, detail)
	}
}

// Once a limit is spent no call in flight gives anything back, so a move gets
// the refusal of a new call, strict or not.
func TestHoldAttemptOnceTheLimitIsSpentAsksForNoRetry(t *testing.T) {
	prices := map[string]float64{"cheap": 0.1, "dear": 0.5}
	for _, tc := range []struct {
		name  string
		level tenant.BudgetLevelConfig
		want  string
	}{
		{"the level's limit", tenant.BudgetLevelConfig{Limit: 1}, "budget exceeded: spent $1.00 of $1.00 daily limit"},
		{"the model's own limit", tenant.BudgetLevelConfig{PerModelAlone: true, PerModel: map[string]float64{"cheap": 5, "dear": 1}},
			"per-model budget exceeded: model 'cheap' as routed spent $1.00 of $1.00 daily limit"},
	} {
		for _, strict := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/strict=%t", tc.name, strict), func(t *testing.T) {
				onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
					cfg := keyBudget(&tc.level)
					cfg.AdmissionEstimate = strict
					p := build(cfg, priceList(prices))
					moving, beside := admit(t, p, holdRulesRC("cheap")), admit(t, p, holdRulesRC("dear"))
					settle(p, beside, "1.00")
					wantNoRetry(t, moveTo(p, moving, "dear"), tc.want)
				})
			})
		}
	}
}

// Under strict admission a move that is too dear alone gets the refusal of a
// new call, and one that only waits for the calls in flight is told to retry.
func TestHoldAttemptUnderStrictAdmissionSaysWhetherWaitingHelps(t *testing.T) {
	prices := map[string]float64{"cheap": 0.1, "fits alone": 0.95, "dear": 5}
	for _, tc := range []struct {
		name    string
		level   tenant.BudgetLevelConfig
		tooDear string
	}{
		{"the level's limit", tenant.BudgetLevelConfig{Limit: 1}, "exceeds the $1.00 left"},
		{"the model's own limit", tenant.BudgetLevelConfig{PerModelAlone: true, PerModel: map[string]float64{"cheap": 1, "fits alone": 1, "dear": 1}},
			"exceeds the $1.00 left (model 'cheap' as routed per-model budget)"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
				cfg := keyBudget(&tc.level)
				cfg.AdmissionEstimate = true
				p := build(cfg, priceList(prices))
				rc, beside := admit(t, p, holdRulesRC("cheap")), admit(t, p, holdRulesRC("cheap"))
				if err := moveTo(p, beside, "fits alone"); tc.level.Limit > 0 {
					wantRetry(t, err)
				} else if err != nil {
					t.Fatalf("refused with nothing held for the model: %s", err.Message)
				} else {
					wantRetry(t, moveTo(p, rc, "fits alone"))
				}
				wantNoRetry(t, moveTo(p, rc, "dear"), tc.tooDear)
			})
		})
	}
}

// A call that ends while an attempt starts leaves no hold behind.
func TestHoldAttemptAfterTheCallEnded(t *testing.T) {
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		p := build(keyBudget(&tenant.BudgetLevelConfig{Limit: 1}), priceList(map[string]float64{"cheap": 0.1, "dear": 0.6}))
		for range 20 {
			rc := admit(t, p, holdRulesRC("cheap"))
			var wg sync.WaitGroup
			wg.Go(func() { moveTo(p, rc, "dear") })
			wg.Go(func() { p.releaseOrgHolds(rc) })
			wg.Wait()
			wantHeld(t, p, 0, nil)
		}
		admit(t, p, holdRulesRC("dear"))
	})
}
