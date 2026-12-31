package budget

import (
	"context"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// A call holds a model once at each level of the config file's budgets, however
// often it is checked for that model, and its own hold never refuses it.

const ownHoldLimit = 5.0 // of each model below, at the key

// ownHoldPlugin prices an attempt by its provider's name in usd; the first
// target is "first". The key and the caller have the per-model limits given.
func ownHoldPlugin(usd map[string]float64, key, user map[string]float64) (*Plugin, *budgetpkg.Tracker) {
	level := func(perModel map[string]float64) config.BudgetLevelConfig {
		return config.BudgetLevelConfig{Limit: 1000, Hard: boolPtr(true), PerModel: perModel}
	}
	tr := budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly",
		Keys:  map[string]config.BudgetLevelConfig{"k1": level(key)},
		Users: map[string]config.BudgetLevelConfig{"u1": level(user)},
	})
	p := New(tr, testPricing(), true, nil)
	p.SetAdmissionEstimator(func(_ context.Context, _ *models.RequestContext, a Attempt) CallEstimate {
		if usd[a.Provider] == 0 {
			return CallEstimate{State: Unestimated}
		}
		return CallEstimate{State: Estimated, USD: usd[a.Provider]}
	})
	return p, tr
}

func ownHoldCall(model string) *models.RequestContext {
	rc := makeRC(model, "first", map[string]string{"auth_key_name": "k1", "auth_key_owner": "u1"})
	rc.Request = &models.ChatCompletionRequest{Model: model}
	return rc
}

// heldAt is what the calls in flight hold of model's limit at the key or the
// caller, while nothing is spent.
func heldAt(tr *budgetpkg.Tracker, key, user, model string, limit float64) float64 {
	return limit - tr.CheckBudgetUsers("", []string{user}, key, model, nil).Remaining
}

func TestFallbackIsNotRefusedForTheCallsOwnHold(t *testing.T) {
	usd := map[string]float64{"first": 3, "same price": 3, "dearer": 4, "cheaper": 1, "fills it": 5, "too dear": 6}
	type hop struct {
		provider, model string
		refused         bool
	}
	for _, tc := range []struct {
		name          string
		asked, routed string
		replayed      string // the fallback a scheduled replay starts with
		before        []hop  // checked before the pipeline runs
		after         []hop
		model         string
		held          float64
	}{
		{name: "same model at another provider", asked: "spare", after: []hop{{"same price", "spare", false}}, held: 3},
		{name: "two fallbacks to one model", asked: "primary", after: []hop{{"same price", "spare", false}, {"same price", "spare", false}}, held: 3},
		{name: "one fallback checked under two names", asked: "primary", after: []hop{{"same price", "openai/spare", false}, {"same price", "spare", false}}, held: 3},
		{name: "one fallback under a longer name too", asked: "primary", after: []hop{{"same price", "openrouter/openai/spare", false}, {"same price", "spare", false}}, held: 3},
		{name: "a dearer provider adds the difference", asked: "spare", after: []hop{{"dearer", "spare", false}}, held: 4},
		{name: "a cheaper provider changes nothing", asked: "spare", after: []hop{{"cheaper", "spare", false}}, held: 3},
		{name: "dearer, cheaper, dearer again", asked: "spare", after: []hop{{"dearer", "spare", false}, {"cheaper", "spare", false}, {"fills it", "spare", false}}, held: 5},
		{name: "the call's own hold fills the limit", asked: "primary", after: []hop{{"fills it", "spare", false}, {"fills it", "spare", false}}, held: 5},
		{name: "its own hold fills the limit and the next price is not known", asked: "primary", after: []hop{{"fills it", "spare", false}, {"not priced", "spare", false}}, held: 5},
		{name: "a provider dearer than the limit holds all of it", asked: "spare", after: []hop{{"too dear", "spare", false}, {"too dear", "spare", false}}, held: 5},
		{name: "a fallback dearer than the limit holds all of it", asked: "primary", after: []hop{{"too dear", "spare", false}, {"dearer", "spare", false}}, held: 5},
		{name: "a fallback chosen before the pipeline runs", asked: "missing", routed: "spare", before: []hop{{"same price", "spare", false}}, held: 3},
		{name: "a dearer fallback chosen before the pipeline runs", asked: "missing", routed: "spare", before: []hop{{"dearer", "spare", false}}, held: 3},
		{name: "an alias checked for its target", asked: "public", routed: "spare", after: []hop{{"same price", "spare", false}}, held: 3},
		{name: "a scheduled replay checked for its fallback", asked: "primary", replayed: "spare", after: []hop{{"same price", "spare", false}}, held: 3},
	} {
		run := func(t *testing.T, p *Plugin, tr *budgetpkg.Tracker) {
			rc := ownHoldCall(tc.asked)
			check := func(hops []hop) {
				t.Helper()
				for i, h := range hops {
					if err := p.CheckHop(context.Background(), rc, h.provider, h.model); (err != nil) != h.refused {
						t.Fatalf("check %d, %s at %q: %v, want refused %t", i+1, h.model, h.provider, err, h.refused)
					}
				}
			}
			check(tc.before)
			if got := heldAt(tr, "k1", "", "spare", ownHoldLimit); got != 0 {
				t.Errorf("$%v of the model held before the pipeline runs", got)
			}
			rc.RoutedModel, rc.FallbackModel = tc.routed, tc.replayed
			if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
				t.Fatalf("the call was refused: %+v", res.Error)
			}
			check(tc.after)
			if got := heldAt(tr, "k1", "", "spare", ownHoldLimit); got != tc.held {
				t.Errorf("the call holds $%v of the model, want $%v", got, tc.held)
			}
			rc.RunFinalizers()
			rc.RunFinalizers()
			if got := heldAt(tr, "k1", "", "spare", ownHoldLimit); got != 0 {
				t.Errorf("$%v of the model still held after the call", got)
			}
			if got := heldAt(tr, "k1", "", "other", 1000); got != 0 {
				t.Errorf("$%v of the total still held after the call", got)
			}
		}
		limits := map[string]float64{"spare": ownHoldLimit}
		t.Run(tc.name, func(t *testing.T) {
			p, tr := ownHoldPlugin(usd, limits, nil)
			run(t, p, tr)
		})
		t.Run(tc.name+", on a shared ledger", func(t *testing.T) {
			client := crossReplicaRedisClient(t)
			p, tr := ownHoldPlugin(usd, limits, nil)
			p.SetRedisBudget(redisstate.NewBudgetStore(client, crossReplicaPrefix(t, client)))
			p.ShareGlobalBudgets()
			run(t, p, tr)
		})
	}
}

// A dry run, and a fallback chosen before the plugin has run, are answered from
// what is spent and held, whatever the call would cost, and hold nothing.
func TestDryRunOfAFallbackOnlyReads(t *testing.T) {
	const spent = "budget exceeded: the per-model budget of a model the request for model 'missing' would fall back to is spent"
	for _, tc := range []struct {
		name        string
		spent, held float64
		fallback    string
		refused     bool
	}{
		{name: "nothing spent or held", fallback: "spare"},
		{name: "less left than the call costs", spent: 4, fallback: "spare"},
		{name: "other calls hold a part", held: 3, fallback: "spare"},
		{name: "spend and other calls leave a little", spent: 1, held: 3, fallback: "spare"},
		{name: "spend and other calls fill the limit", spent: 2, held: 3, fallback: "spare", refused: true},
		{name: "other calls fill the limit", held: 5, fallback: "spare", refused: true},
		{name: "all spent", spent: 5, fallback: "spare", refused: true},
		{name: "all spent, under a longer name", spent: 5, fallback: "openrouter/openai/spare", refused: true},
		{name: "all spent of another model", spent: 5, fallback: "other"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, tr := ownHoldPlugin(map[string]float64{"first": tc.held, "second": 3}, map[string]float64{"spare": ownHoldLimit}, nil)
			other := ownHoldCall("spare")
			if res := p.ProcessRequest(context.Background(), other); res.Error != nil {
				t.Fatal(res.Error)
			}
			tr.RecordSpend("", "", "k1", "spare", nil, tc.spent)
			for i := range 4 {
				rc := ownHoldCall("missing")
				if i%2 == 0 {
					rc.Flags.AdmissionDryRun = &models.AdmissionDryRun{}
				}
				err := p.CheckHop(context.Background(), rc, "second", tc.fallback)
				if (err != nil) != tc.refused {
					t.Errorf("check %d: %v, want refused %t", i+1, err, tc.refused)
				}
				if err != nil && (!strings.Contains(err.Message, spent) || strings.Contains(err.Message, "worst-case cost")) {
					t.Errorf("check %d says %q, want that the limit is spent", i+1, err.Message)
				}
			}
			if got := heldAt(tr, "k1", "", "spare", ownHoldLimit) - tc.spent; got != tc.held {
				t.Errorf("$%v of the model held after the checks, want the other call's $%v", got, tc.held)
			}
			other.RunFinalizers()
		})
	}
}

// A request is reused once it is released: a dry run leaves nothing with it for
// the call that gets it next.
func TestDryRunLeavesNothingForTheNextCall(t *testing.T) {
	p, tr := ownHoldPlugin(map[string]float64{"first": 3, "second": 3}, map[string]float64{"spare": ownHoldLimit}, nil)
	for i := range 50 {
		for _, dryRun := range []bool{true, false} {
			rc := models.AcquireRequestContext()
			rc.Model, rc.Provider, rc.Request = "primary", "first", &models.ChatCompletionRequest{Model: "primary"}
			rc.Metadata["auth_key_name"] = "k1"
			if dryRun {
				rc.Flags.AdmissionDryRun = &models.AdmissionDryRun{}
			} else if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
				t.Fatal(res.Error)
			}
			if err := p.CheckHop(context.Background(), rc, "second", "spare"); err != nil {
				t.Fatalf("round %d, dry run %t: refused: %v", i+1, dryRun, err)
			}
			rc.Release()
			if got := heldAt(tr, "k1", "", "spare", ownHoldLimit); got != 0 {
				t.Fatalf("round %d, dry run %t: $%v still held", i+1, dryRun, got)
			}
		}
	}
}

// A call that starts by filling its model's limit may still move to another
// provider of the model, whether its price there is known or not.
func TestCallThatFillsTheLimitMayMoveToAnotherProvider(t *testing.T) {
	for _, provider := range []string{"second", "not priced"} {
		p, tr := ownHoldPlugin(map[string]float64{"first": 3, "second": 3}, map[string]float64{"spare": 3}, nil)
		rc := ownHoldCall("spare")
		if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
			t.Fatal(res.Error)
		}
		if err := p.CheckHop(context.Background(), rc, provider, "spare"); err != nil {
			t.Errorf("%s: a call of $3 was refused with a limit of $3: %v", provider, err)
		}
		if p.CheckHop(context.Background(), ownHoldCall("primary"), provider, "spare") == nil {
			t.Errorf("%s: another call passed a limit that is full", provider)
		}
		rc.RunFinalizers()
		if got := heldAt(tr, "k1", "", "spare", 3); got != 0 {
			t.Errorf("%s: $%v still held after the call", provider, got)
		}
	}
}

// Beside another call a fallback may fill the limit exactly, though the sums of what
// the calls hold round, and may not pass it by the least amount.
func TestFallbackMayFillTheLimitExactly(t *testing.T) {
	for provider, refused := range map[string]bool{"fills it": false, "a micro-dollar over": true} {
		p, _ := ownHoldPlugin(map[string]float64{"first": 0.2, "small": 0.1, "fills it": 0.5, "a micro-dollar over": 0.500001}, map[string]float64{"spare": 0.6}, nil)
		other, rc := ownHoldCall("spare"), ownHoldCall("spare")
		other.Provider = "small"
		for _, call := range []*models.RequestContext{other, rc} {
			if res := p.ProcessRequest(context.Background(), call); res.Error != nil {
				t.Fatal(res.Error)
			}
		}
		if err := p.CheckHop(context.Background(), rc, provider, "spare"); (err != nil) != refused {
			t.Errorf("%s: %v, want refused %t", provider, err, refused)
		}
		rc.RunFinalizers()
		other.RunFinalizers()
	}
}

// A fallback is sent while anything is left of its model's limit, though it can cost
// more than that, when no other call holds a part of it. It holds what is left, so a
// second one waits for it. A limit that is spent refuses it.
func TestAFallbackIsSentWhileAnythingIsLeft(t *testing.T) {
	ctx := context.Background()
	for _, tc := range []struct {
		name        string
		limit       float64
		spent, held float64 // before the fallback, and by it
		refused     bool
	}{
		{name: "a limit below one call", limit: 2, held: 2},
		{name: "less left than one call", limit: 5, spent: 4, held: 1},
		{name: "as much left as one call", limit: 5, spent: 2, held: 3},
		{name: "the limit is spent", limit: 2, spent: 2, refused: true},
		{name: "the limit is passed", limit: 2, spent: 2.5, refused: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, tr := ownHoldPlugin(map[string]float64{"first": 3, "second": 3}, map[string]float64{"spare": tc.limit}, nil)
			tr.RecordSpend("", "", "k1", "spare", nil, tc.spent)
			calls := []*models.RequestContext{ownHoldCall("primary"), ownHoldCall("primary")}
			for _, rc := range calls {
				if res := p.ProcessRequest(ctx, rc); res.Error != nil {
					t.Fatal(res.Error)
				}
			}
			if err := p.CheckHop(ctx, calls[0], "second", "spare"); (err != nil) != tc.refused {
				t.Fatalf("%v, want refused %t", err, tc.refused)
			}
			if tc.refused {
				return
			}
			if got := heldAt(tr, "k1", "", "spare", tc.limit) - tc.spent; got != tc.held {
				t.Errorf("the fallback holds $%v, want $%v", got, tc.held)
			}
			if p.CheckHop(ctx, calls[1], "second", "spare") == nil {
				t.Error("a second fallback passed beside the first")
			}
			calls[0].RunFinalizers()
			if err := p.CheckHop(ctx, calls[1], "second", "spare"); err != nil {
				t.Errorf("refused after the first one ended: %v", err)
			}
			calls[1].RunFinalizers()
			if got := heldAt(tr, "k1", "", "spare", tc.limit) - tc.spent; got != 0 {
				t.Errorf("$%v still held after the calls", got)
			}
		})
	}
}

// A refusal tells how much of the limit is left: what is not spent and not held
// by other calls.
func TestRefusedFallbackTellsWhatIsLeft(t *testing.T) {
	p, _ := ownHoldPlugin(map[string]float64{"first": 3, "second": 3}, map[string]float64{"spare": ownHoldLimit}, nil)
	other, rc := ownHoldCall("spare"), ownHoldCall("primary")
	for _, call := range []*models.RequestContext{other, rc} {
		if res := p.ProcessRequest(context.Background(), call); res.Error != nil {
			t.Fatal(res.Error)
		}
		defer call.RunFinalizers()
	}
	err := p.CheckHop(context.Background(), rc, "second", "spare")
	if err == nil {
		t.Fatal("a fallback of $3 passed beside another call's $3, with a limit of $5")
	}
	if !strings.Contains(err.Message, "exceeds the $2.00 left") {
		t.Errorf("the refusal says %q, want that $2.00 is left", err.Message)
	}
}

// Holds begin when the plugin runs and end with the request, whatever ends it.
func TestHoldsEndWithTheRequest(t *testing.T) {
	ctx := context.Background()
	hop := func(t *testing.T, p *Plugin, rc *models.RequestContext) {
		if err := p.CheckHop(ctx, rc, "second", "spare"); err != nil {
			t.Fatal(err)
		}
	}
	for _, tc := range []struct {
		name  string
		asked string
		end   func(t *testing.T, p *Plugin, rc *models.RequestContext)
	}{
		{"answered", "primary", func(t *testing.T, p *Plugin, rc *models.RequestContext) { p.ProcessResponse(ctx, rc) }},
		{"failed", "primary", func(t *testing.T, p *Plugin, rc *models.RequestContext) { rc.RunFinalizers() }},
		{"refused", "full", func(t *testing.T, p *Plugin, rc *models.RequestContext) { rc.RunFinalizers() }},
		{"checked after its answer", "primary", func(t *testing.T, p *Plugin, rc *models.RequestContext) {
			p.ProcessResponse(ctx, rc)
			hop(t, p, rc)
		}},
		{"checked after its end", "primary", func(t *testing.T, p *Plugin, rc *models.RequestContext) {
			rc.RunFinalizers()
			hop(t, p, rc)
		}},
		{"run after its end", "primary", func(t *testing.T, p *Plugin, rc *models.RequestContext) {
			rc.RunFinalizers()
			if res := p.ProcessRequest(ctx, rc); res.Error != nil {
				t.Fatal(res.Error)
			}
		}},
		{"run again", "primary", func(t *testing.T, p *Plugin, rc *models.RequestContext) {
			if res := p.ProcessRequest(ctx, rc); res.Error != nil {
				t.Fatal(res.Error)
			}
			hop(t, p, rc)
			rc.RunFinalizers()
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, tr := ownHoldPlugin(map[string]float64{"first": 3, "second": 3}, map[string]float64{"spare": ownHoldLimit, "full": 1}, nil)
			rc := ownHoldCall(tc.asked)
			hop(t, p, rc)
			if res := p.ProcessRequest(ctx, rc); (res.Error != nil) != (tc.asked == "full") {
				t.Fatalf("the call ended with %+v", res.Error)
			}
			if tc.asked != "full" {
				hop(t, p, rc)
			}
			tc.end(t, p, rc)
			for model, limit := range map[string]float64{"spare": ownHoldLimit, "other": 1000} {
				if got := heldAt(tr, "k1", "", model, limit); got != 0 {
					t.Errorf("$%v of %s still held", got, model)
				}
			}
			p.trackerHolds.Range(func(any, any) bool {
				t.Error("the plugin still keeps the request")
				return true
			})
		})
	}
}

// The model that serves a call holds its limit however the call got to it: one
// call of $3 passes a limit of $5, a second one beside it does not.
func TestModelThatServesHoldsTheLimit(t *testing.T) {
	ctx := context.Background()
	for name, start := range map[string]func(*Plugin) (*models.RequestContext, bool){
		"a fallback chosen before the pipeline runs": func(p *Plugin) (*models.RequestContext, bool) {
			rc := ownHoldCall("missing")
			if p.CheckHop(ctx, rc, "second", "spare") != nil {
				return rc, false
			}
			rc.RoutedModel = "spare"
			return rc, p.ProcessRequest(ctx, rc).Error == nil
		},
		"an alias": func(p *Plugin) (*models.RequestContext, bool) {
			rc := ownHoldCall("public")
			rc.RoutedModel = "spare"
			return rc, p.ProcessRequest(ctx, rc).Error == nil && p.AdmitModel(ctx, rc, "spare") == nil
		},
		"a scheduled replay": func(p *Plugin) (*models.RequestContext, bool) {
			rc := ownHoldCall("primary")
			rc.FallbackModel = "spare"
			return rc, p.ProcessRequest(ctx, rc).Error == nil && p.AdmitModel(ctx, rc, "spare") == nil
		},
	} {
		// The name asked for has a limit of its own too, or none.
		for _, limits := range []map[string]float64{{"spare": 5}, {"spare": 5, "missing": 50, "public": 50, "primary": 50}} {
			t.Run(fmt.Sprintf("%s, %d limits", name, len(limits)), func(t *testing.T) {
				p, tr := ownHoldPlugin(map[string]float64{"first": 3, "second": 3, "": 3}, limits, nil)
				one, ok := start(p)
				if !ok {
					t.Fatal("the only call of $3 was refused with a limit of $5")
				}
				if got := heldAt(tr, "k1", "", "spare", 5); got != 3 {
					t.Errorf("the call holds $%v of the model that serves it, want $3", got)
				}
				two, ok := start(p)
				if ok {
					t.Error("two calls of $3 passed a limit of $5")
				}
				one.RunFinalizers()
				two.RunFinalizers()

				for range 200 {
					var wg sync.WaitGroup
					var passed atomic.Int32
					calls := make([]*models.RequestContext, 2)
					for i := range calls {
						wg.Add(1)
						go func() {
							defer wg.Done()
							rc, ok := start(p)
							if calls[i] = rc; ok {
								passed.Add(1)
							}
						}()
					}
					wg.Wait()
					if passed.Load() > 1 {
						t.Fatal("two calls of $3 at once passed a limit of $5")
					}
					for _, rc := range calls {
						rc.RunFinalizers()
					}
				}
				for model := range limits {
					if got := heldAt(tr, "k1", "", model, limits[model]); got != 0 {
						t.Errorf("$%v of %s still held after the calls", got, model)
					}
				}
			})
		}
	}
}

// A call is held under the name that its spend is booked under: the fallback's,
// whether the model asked for has a limit too or not.
func TestHoldAndSpendAreUnderOneName(t *testing.T) {
	ctx := context.Background()
	for _, limits := range []map[string]float64{{"spare": 5}, {"spare": 5, "missing": 50}} {
		p, tr := ownHoldPlugin(map[string]float64{"first": 3, "second": 3}, limits, nil)
		rc := ownHoldCall("missing")
		if err := p.CheckHop(ctx, rc, "second", "spare"); err != nil {
			t.Fatal(err)
		}
		rc.RoutedModel = "spare"
		if res := p.ProcessRequest(ctx, rc); res.Error != nil {
			t.Fatal(res.Error)
		}
		for model, limit := range limits {
			want := map[string]float64{"spare": 3}[model]
			if got := heldAt(tr, "k1", "", model, limit); got != want {
				t.Errorf("limits %v: $%v held of %s, want $%v", limits, got, model, want)
			}
		}
		rc.Metadata["cost"] = "1"
		p.ProcessResponse(ctx, rc)
		if _, booked := tr.GetSpend("key", "k1"); booked["spare"] != 1 || booked["missing"] != 0 {
			t.Errorf("limits %v: booked %v, want $1 for spare", limits, booked)
		}
		if got := heldAt(tr, "k1", "", "spare", 5); got != 1 {
			t.Errorf("limits %v: $%v spent or held after the call, want the $1 spent", limits, got)
		}
	}
}

// The holds of the other calls count, and count once.
func TestFallbackCountsTheHoldsOfOtherCallsOnce(t *testing.T) {
	for _, tc := range []struct {
		name, asked, fallback string
	}{
		{"fallback to another model", "primary", "spare"},
		{"fallback under a longer name", "primary", "openrouter/openai/spare"},
		{"fallback to the same model", "spare", "spare"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, tr := ownHoldPlugin(map[string]float64{"first": 3, "second": 3, "dearer": 5}, map[string]float64{"spare": 10}, nil)
			admit := func() (*models.RequestContext, bool) {
				rc := ownHoldCall(tc.asked)
				res := p.ProcessRequest(context.Background(), rc)
				return rc, res.Error == nil && p.CheckHop(context.Background(), rc, "second", tc.fallback) == nil
			}
			var calls []*models.RequestContext
			for i := range 3 {
				rc, ok := admit()
				if !ok {
					t.Fatalf("call %d of $3 refused with a limit of $10", i+1)
				}
				calls = append(calls, rc)
			}
			fourth, ok := admit()
			if ok {
				t.Error("a fourth call of $3 passed a limit of $10")
			}
			if p.CheckHop(context.Background(), calls[0], "dearer", tc.fallback) == nil {
				t.Error("a call moved from $3 to $5 beside $6 of other calls, with a limit of $10")
			}
			for _, rc := range append(calls, fourth) {
				rc.RunFinalizers()
			}
			if got := heldAt(tr, "k1", "", "spare", 10); got != 0 {
				t.Errorf("$%v still held after the calls", got)
			}
		})
	}
}

// Levels book one call under different names: the caller only limits the name
// asked for, the key both. Each gets what it does not hold yet.
func TestFallbackAddsToEachLevelWhatItDoesNotHoldYet(t *testing.T) {
	p, tr := ownHoldPlugin(map[string]float64{"first": 3, "dearer": 4},
		map[string]float64{"public": 5, "spare": 5}, map[string]float64{"public": 5})
	rc := ownHoldCall("public")
	rc.RoutedModel = "spare"
	if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
		t.Fatal(res.Error)
	}
	check := func(when string, keyPublic, keySpare, userPublic float64) {
		t.Helper()
		got := [3]float64{heldAt(tr, "k1", "", "public", 5), heldAt(tr, "k1", "", "spare", 5), heldAt(tr, "", "u1", "public", 5)}
		if want := [3]float64{keyPublic, keySpare, userPublic}; got != want {
			t.Errorf("%s: held at key/public, key/spare, user/public = %v, want %v", when, got, want)
		}
	}
	check("at the start", 0, 3, 3)
	if err := p.CheckHop(context.Background(), rc, "dearer", "public"); err != nil {
		t.Fatal(err)
	}
	check("after the fallback", 4, 3, 4)
	rc.RunFinalizers()
	check("after the call", 0, 0, 0)
}

// Many calls at once, each with several fallbacks to one model, never pass its
// limit together, and leave nothing held however they end.
func TestFallbacksAtOnceStayWithinTheModelLimit(t *testing.T) {
	const limit = 10
	p, tr := ownHoldPlugin(map[string]float64{"first": 2, "second": 3, "third": 4}, map[string]float64{"spare": limit}, nil)
	var mu sync.Mutex
	var inUse, most float64
	use := func(usd float64) {
		mu.Lock()
		defer mu.Unlock()
		inUse += usd
		most = max(most, inUse)
	}
	var wg sync.WaitGroup
	for i := range 48 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for n := range 40 {
				rc := ownHoldCall([]string{"primary", "spare", "missing"}[(i+n)%3])
				mine := 0.0
				raise := func(ok bool, usd float64) {
					if ok && usd > mine {
						use(usd - mine)
						mine = usd
					}
				}
				if rc.Model == "missing" && p.CheckHop(context.Background(), rc, "second", "spare") == nil {
					rc.RoutedModel = "spare"
				}
				res := p.ProcessRequest(context.Background(), rc)
				if rc.Model == "spare" || rc.RoutedModel == "spare" {
					raise(res.Error == nil, 2)
				}
				if res.Error == nil {
					raise(p.CheckHop(context.Background(), rc, "second", "openrouter/openai/spare") == nil, 3)
					raise(p.CheckHop(context.Background(), rc, "third", "spare") == nil, 4)
				}
				use(-mine)
				if n%2 == 0 { // answered; the others failed or their client left
					p.ProcessResponse(context.Background(), rc)
				}
				rc.RunFinalizers()
			}
		}()
	}
	wg.Wait()
	if most > limit {
		t.Errorf("calls of $%v ran at once with a limit of $%d", most, limit)
	}
	if got := heldAt(tr, "k1", "", "spare", limit); got != 0 {
		t.Errorf("$%v of the model still held after the calls", got)
	}
	if got := heldAt(tr, "k1", "", "other", 1000); got != 0 {
		t.Errorf("$%v of the total still held after the calls", got)
	}
}

// The last call that was sent says whether credits pay for the request. A provider on an
// own key that could not be set up after it was never called.
func TestAProviderThatWasNeverCalledDoesNotSayWhoPays(t *testing.T) {
	rc := makeRC("m", "p", nil)
	rc.AddAttempt(models.Attempt{Provider: "p", CredentialType: models.CredentialManaged, Outcome: models.OutcomeError})
	rc.AddAttempt(models.Attempt{Provider: "lost", CredentialType: models.CredentialBYOK, Outcome: models.OutcomeError, NotSent: true})
	rc.AddAttempt(models.Attempt{Provider: "p", CredentialType: models.CredentialManaged, Outcome: models.OutcomeSkipped})
	if !servedOnCredits(rc) {
		t.Error("the request counts as one on an own key")
	}
}
