package credits

import (
	"context"
	"strconv"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost/finalcosttest"
	"github.com/futureagi/agentcc-gateway/internal/billing/inclusive"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A stream that its caller stopped is charged the larger of the price of its text and
// Pricing.StoppedMicros, and never more than its hold, when it waited in vain for its cost
// or when too many calls of its organization wait. Any other one keeps its price.
func TestStoppedStreamCharge(t *testing.T) {
	const hold, unanswered, stopped = 1000, 700, 300
	const catalog, catalogMax = string(models.CostSourceCatalog), string(models.CostSourceCatalogMax)
	noID := func(a *models.Attempt) { a.StreamCostLookup = models.CostLookup{} }
	fee := func(micros int64) func(*models.Attempt) {
		return func(a *models.Attempt) { a.Pricing.FeeMicros = micros }
	}
	noAnswer := func(a *models.Attempt) { a.DispatchedWithoutUsage = true }
	for name, tc := range map[string]struct {
		text, hold int64
		change     func(*models.Attempt)
		atOnce     int64
		waited     int64 // and at the organization's limit; atOnce for a call that never waits
		source     string
	}{
		"no text":               {0, hold, nil, 0, stopped, catalogMax},
		"a short text":          {299, hold, nil, 299, stopped, catalogMax},
		"an equal text":         {stopped, hold, nil, stopped, stopped, catalog},
		"a long text":           {301, hold, nil, 301, 301, catalog},
		"a text above the hold": {1001, hold, nil, 1001, hold, catalogMax},
		"a free model":          {0, 0, nil, 0, 0, ""},
		"no generation id":      {299, hold, noID, 299, 299, catalog},
		"no id and no text":     {0, hold, noID, 0, 0, ""},
		"a fee and no text":     {0, hold, fee(50), 0, stopped + 50, catalogMax},
		"a fee and a long text": {301, hold, fee(50), 301, 351, catalogMax},
		"a fee above the hold":  {0, hold, fee(5000), 0, hold, catalogMax},
		"a fee and no id":       {299, hold, func(a *models.Attempt) { fee(50)(a); noID(a) }, 299, 299, catalog},
		"two ids":               {299, hold, func(a *models.Attempt) { a.Generation.ID = "gen-2" }, 299, 299, catalog},
		"not by its caller":     {299, hold, func(a *models.Attempt) { a.CallerStopped = false }, 299, 299, catalog},
		"a time limit ended it": {299, hold, func(a *models.Attempt) { a.CallerStopped = false; noAnswer(a) }, unanswered, unanswered, catalogMax},
		"no answer and a stop":  {0, hold, func(a *models.Attempt) { fee(50)(a); noAnswer(a) }, unanswered, unanswered, catalogMax},
	} {
		for _, mode := range []string{"at once", "waited", "at its limit"} {
			t.Run(name+" "+mode, func(t *testing.T) {
				wait := mode == "waited"
				g := newManagedGateway(t, 1_000_000)
				rc := stoppedRequest(t, g, name, tc.text, tc.hold, unanswered, stopped)
				defer rc.Release()
				if tc.change != nil {
					rc.UpdateAttempt(rc.AttemptsSnapshot()[0].AttemptID, tc.change)
				}
				want, source := tc.atOnce, string(models.CostSourceCatalog)
				if tc.atOnce == tc.waited {
					source = tc.source
				}
				switch mode {
				case "waited":
					want, source = tc.waited, tc.source
					waitInVain(g, rc)
				case "at its limit":
					want, source = tc.waited, tc.source
					endAtItsLimit(g, rc)
				default:
					g.plugin.ProcessResponse(context.Background(), rc)
				}
				if tc.atOnce != tc.waited && rc.Billing.WaitsForCost != wait {
					t.Fatalf("the call waits: %v", rc.Billing.WaitsForCost)
				}

				acct, recs := g.account(t), g.records(t)
				if acct.SpentMicros != want || acct.HeldMicros != 0 {
					t.Fatalf("spent %d, held %d; want %d and nothing held", acct.SpentMicros, acct.HeldMicros, want)
				}
				if len(recs) != 1 || (recs[0]["kind"] == "void") != (want == 0) {
					t.Fatalf("records = %v, want one, a void only for a charge of 0", recs)
				}
				if got := recs[0]["cost_source"]; want > 0 && got != source {
					t.Errorf("cost source %q, want %q", got, source)
				}
				told := rc.Billing.Charge
				if rc.Billing.WaitsForCost {
					if told.Known || !told.Billable {
						t.Errorf("the caller of a call that waits is told %+v", told)
					}
				} else if !told.Known || told.Micros != want || told.Billable != (want > 0) {
					t.Errorf("the caller is told %+v, want %d", told, want)
				}
			})
		}
	}
}

// A request that is marked as without an answer is charged at its hold, also when its
// caller stopped it and it waited.
func TestStoppedStreamOfAMarkedRequest(t *testing.T) {
	g := newManagedGateway(t, 1_000_000)
	rc := stoppedRequest(t, g, "req", 0, 1000, 700, 300)
	defer rc.Release()
	rc.UpdateAttempt(rc.AttemptsSnapshot()[0].AttemptID, func(a *models.Attempt) { a.Pricing.FeeMicros = 50 })
	rc.Metadata[metaUsageUnreadable] = UsageDispatchedWithoutUsage
	waitInVain(g, rc)
	if acct := g.account(t); acct.SpentMicros != 700 || !rc.Billing.WaitsForCost {
		t.Errorf("spent %d, waits %v; want 700 after a wait", acct.SpentMicros, rc.Billing.WaitsForCost)
	}
}

// waitInVain ends rc's request on a gateway whose provider tells no cost.
func waitInVain(g *managedGateway, rc *models.RequestContext) {
	clock := time.Now()
	g.plugin.SetLateCosts(LateCosts{
		Store: &finalcosttest.Store{}, Limits: finalcost.Limits{Pending: 1, PendingPerOrg: 1}, Lookups: []time.Duration{firstLookup},
		Cost: func(context.Context, finalcost.Record) (int64, error) { return 0, inclusive.ErrNoCost },
		Now:  func() time.Time { return clock },
	})
	g.plugin.ProcessResponse(context.Background(), rc)
	clock = clock.Add(firstLookup)
	g.plugin.LateCostWorker().Step(context.Background())
}

// endAtItsLimit ends rc's request while as many calls of its organization wait as may.
func endAtItsLimit(g *managedGateway, rc *models.RequestContext) {
	g.plugin.SetLateCosts(LateCosts{Store: &finalcosttest.Store{}, Limits: finalcost.Limits{Pending: 1}, Lookups: []time.Duration{firstLookup}})
	g.plugin.ProcessResponse(context.Background(), rc)
}

// The other attempts of the request keep their price, stopped or not, and the charge names
// more than one source as that of the request.
func TestStoppedStreamLeavesTheOtherAttempts(t *testing.T) {
	for source, want := range map[models.CostSource]models.CostSource{
		models.CostSourceCatalogMax:       models.CostSourceCatalogMax,
		models.CostSourceProviderReported: models.CostSourceCatalog, // as the cost plugin wrote it
	} {
		for name, end := range map[string]func(*managedGateway, *models.RequestContext){"waited": waitInVain, "at its limit": endAtItsLimit} {
			t.Run(string(source)+" "+name, func(t *testing.T) {
				g := newManagedGateway(t, 1_000_000)
				rc := stoppedRequest(t, g, "req-two", 40, 1000, 700, 300)
				defer rc.Release()
				first := rc.AttemptsSnapshot()[0]
				stopped := first
				stopped.AttemptID, stopped.FinancialID, stopped.Kind = "", "", models.AttemptModelFallback
				rc.UpdateAttempt(first.AttemptID, func(a *models.Attempt) {
					a.UnfinishedStream, a.StreamCostLookup = false, models.CostLookup{}
					a.BilledCostMicros, a.UpstreamCostMicros, a.CostSource = 70, 67, source
				})
				rc.AddAttempt(stopped)
				rc.Billing.BilledMicros += 70
				end(g, rc)
				recs := g.records(t)
				if acct := g.account(t); acct.SpentMicros != 370 || len(recs) != 1 || recs[0]["cost_source"] != string(want) {
					t.Fatalf("spent %d, records %v; want 300 for the stopped stream and 70 for the other attempt, from %s", acct.SpentMicros, recs, want)
				}
			})
		}
	}
}

// StoppedMicros is the estimate for the call's own output limit, at most
// managed.reserve_default_output_tokens.
func TestStoppedMicrosBoundsTheOutput(t *testing.T) {
	most := DefaultSettings().ReserveDefaultOutputTokens
	estimate := func(limit int, stream bool) (stopped, unanswered int64) {
		g := newManagedGateway(t, 1_000_000_000)
		rc := managedRequest("req-"+strconv.Itoa(limit), limit)
		defer rc.Release()
		if rc.IsStream = stream; limit == 0 {
			rc.Request.MaxTokens = nil
		}
		if res := g.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
			t.Fatal(res.Error)
		}
		p := models.NewAttemptPricing(&rc.Billing)
		if p.StoppedMicros != nil {
			stopped = p.StoppedMicros(rc)
		}
		return stopped, p.WithoutUsage()
	}
	_, atMost := estimate(most, true)
	for _, tc := range []struct {
		limit int
		less  bool // than the charge without an answer
	}{{1000, false}, {most, false}, {most + 1, true}, {32_000, true}, {0, false}} {
		stopped, unanswered := estimate(tc.limit, true)
		if want := min(unanswered, atMost); stopped <= 0 || stopped != want || (stopped < unanswered) != tc.less {
			t.Errorf("limit %d: %d, want %d; without an answer %d", tc.limit, stopped, want, unanswered)
		}
	}
	if stopped, _ := estimate(1000, false); stopped != 0 {
		t.Errorf("a call that does not stream has %d, want 0", stopped)
	}
}

// stoppedRequest is a held request whose one attempt is a stream that its caller
// stopped, whose cost can be asked for, and that the cost plugin priced at text.
func stoppedRequest(t *testing.T, g *managedGateway, id string, text, hold, unanswered, stopped int64) *models.RequestContext {
	t.Helper()
	rc := heldManagedRequest(t, g, id, models.OutcomeCancelled, models.ErrClassCancelled)
	rc.UpdateAttempt(rc.AttemptsSnapshot()[0].AttemptID, func(a *models.Attempt) {
		a.UnfinishedStream, a.CallerStopped = true, true
		a.StreamCostLookup = models.CostLookup{GenerationID: "gen-1", Credential: "key-1"}
		a.Pricing = &models.AttemptPricing{HoldMicros: hold, UnansweredMicros: &unanswered, StoppedMicros: func(*models.RequestContext) int64 { return stopped }}
		a.Billable, a.BilledCostMicros, a.CostSource = text > 0, text, models.CostSourceCatalog
	})
	rc.Billing.BilledMicros, rc.Billing.AttemptHoldMicros = text, hold
	rc.Billing.Charge = models.ChargeEvidence{Finalized: true, Known: true, Billable: text > 0, Micros: text}
	if text > 0 {
		rc.Billing.CostSource, rc.Billing.UsageEstimated = models.CostSourceCatalog, true
		publishCost(rc, rc.Billing.CostSource)
	}
	return rc
}

// A fallback that is held and then not sent does not change what the stream before it is
// charged when its cost does not come.
func TestSkippedFallbackLeavesTheStoppedStream(t *testing.T) {
	charge := func(skipped bool) int64 {
		g := newManagedGateway(t, 1_000_000_000)
		dear := sonnet
		dear.Prompt, dear.Completion = 10*sonnet.Prompt, 10*sonnet.Completion
		g.plugin.SetPrices(func(_, model, _ string) (models.PriceCard, bool) {
			if model == "dear" {
				return dear, true
			}
			return sonnet, true
		})
		rc := managedRequest("req-skipped", 32_000)
		defer rc.Release()
		rc.IsStream = true
		if res := g.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
			t.Fatal(res.Error)
		}
		rc.AddAttempt(models.Attempt{
			Kind: models.AttemptPrimary, Provider: rc.Provider, Model: rc.Request.Model, CredentialType: models.CredentialManaged,
			Outcome: models.OutcomeCancelled, ErrorClass: models.ErrClassCancelled, UnfinishedStream: true, CallerStopped: true,
			StreamCostLookup: models.CostLookup{GenerationID: "gen-1", Credential: "key-1"}, Pricing: models.NewAttemptPricing(&rc.Billing),
		})
		if held := g.account(t).HeldMicros; skipped {
			if ok, err := g.plugin.ReserveAdd(rc, rc.Provider, "dear"); !ok || err != nil || g.account(t).HeldMicros <= held {
				t.Fatalf("the fallback is not held: %v, %v", ok, err)
			}
			g.plugin.ReleaseLastAdd(rc)
			if got := g.account(t).HeldMicros; got != held || rc.Billing.HoldMicros != held {
				t.Errorf("held %d, the request says %d; want %d as before the fallback", got, rc.Billing.HoldMicros, held)
			}
		}
		waitInVain(g, rc)
		if held := g.account(t).HeldMicros; held != 0 || !rc.Billing.WaitsForCost {
			t.Errorf("held %d at the end, the call waited: %v", held, rc.Billing.WaitsForCost)
		}
		return g.account(t).SpentMicros
	}
	if alone, after := charge(false), charge(true); alone == 0 || after != alone {
		t.Errorf("charged %d after a skipped fallback, want %d as without it", after, alone)
	}
}
