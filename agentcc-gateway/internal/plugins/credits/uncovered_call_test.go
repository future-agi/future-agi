package credits

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"net/http"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// uncoveredRig is an org on ledger whose calls with a file are estimated at
// estimate micros and can cost bound. A balance between the two runs one of them
// on its estimate.
type uncoveredRig struct {
	*testing.T
	g               *managedGateway
	ledger          *OrgLedger
	org             string
	estimate, bound int64
}

func newUncoveredRig(t *testing.T, ledger *OrgLedger, org string) *uncoveredRig {
	t.Helper()
	g := newManagedGateway(t, 0)
	g.plugin.SetOrgLedger(ledger, true)
	r := &uncoveredRig{T: t, g: g, ledger: ledger, org: org + "-probe"}
	ledger.SetMicros(r.org, 1_000_000_000)
	probe, refused := r.call("probe-" + org)
	if refused != nil {
		t.Fatal(refused)
	}
	r.estimate, r.bound = todaysHold(g, probe, 0), probe.Billing.HoldMicros
	probe.RunFinalizers()
	r.org = org
	if r.bound < 20*r.estimate {
		t.Fatalf("estimate %d and bound %d are too close for these tests", r.estimate, r.bound)
	}
	return r
}

// request is a call of r's org with content.
func (r *uncoveredRig) request(id, content string) *models.RequestContext {
	rc := managedRequest(id, 1_000)
	rc.Metadata["org_id"] = r.org
	rc.Request.Messages[0].Content = json.RawMessage(content)
	r.Cleanup(rc.Release) // once: it goes back to a pool. RunFinalizers ends a call before that
	return rc
}

// call starts a call with a file.
func (r *uncoveredRig) call(id string) (*models.RequestContext, *models.APIError) {
	rc := r.request(id, aFile)
	return rc, r.g.plugin.ProcessRequest(context.Background(), rc).Error
}

func (r *uncoveredRig) mustRun(id string, hold int64) *models.RequestContext {
	r.Helper()
	rc, refused := r.call(id)
	if refused != nil || rc.Billing.HoldMicros != hold {
		r.Fatalf("%s: %v, held %d; want it to run on %d", id, refused, rc.Billing.HoldMicros, hold)
	}
	return rc
}

// mustWait checks that a call is refused because another one runs uncovered.
func (r *uncoveredRig) mustWait(id string) {
	r.Helper()
	rc, refused := r.call(id)
	if refused == nil {
		r.Fatalf("%s ran beside another call that the balance does not cover, on %d", id, rc.Billing.HoldMicros)
	}
	if _, meta := writeBody(r.T, refused); meta["limit_source"] != models.LimitSourceInFlight {
		r.Fatalf("%s: %v, want the in-flight 402", id, meta)
	}
}

func (r *uncoveredRig) held(want int64) {
	r.Helper()
	if a, err := r.ledger.Account(context.Background(), r.org); err != nil || a.HeldMicros != want {
		r.Errorf("account %+v, %v; want %d held", a, err, want)
	}
}

// end finishes rc, which cost micros.
func (r *uncoveredRig) end(rc *models.RequestContext, micros int64) {
	rc.Billing.BilledMicros = micros
	r.g.plugin.ProcessResponse(context.Background(), rc)
	rc.RunFinalizers()
}

// A call that the balance does not cover runs on its estimate, one at a time.
// The others get the answer that a call gets while credit is held in flight,
// which callers and our own jobs repeat.
func TestOneUncoveredCallRunsAtATime(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			r := newUncoveredRig(t, rig.ledger, testOrg)
			balance := 10 * r.estimate
			r.ledger.SetMicros(r.org, balance)
			first := r.mustRun("req-1", r.estimate)
			_, refused := r.call("req-2")
			if refused == nil {
				t.Fatal("a second call ran beside it")
			}
			w, meta := writeBody(t, refused)
			for field, want := range map[string]any{
				"code": codeCreditsInsufficient, "limit_source": "agentcc_in_flight", "remedy_hint": "retry", "scope": "org",
				"required_usd": billing.MicrosToUSD(r.bound), "available_usd": billing.MicrosToUSD(balance - r.estimate),
			} {
				if meta[field] != want {
					t.Errorf("%s = %v, want %v", field, meta[field], want)
				}
			}
			if w.Code != http.StatusPaymentRequired || w.Header().Get("Retry-After") != "2" || refused.Message != models.CreditsInFlightMessage(false) {
				t.Errorf("HTTP %d, Retry-After %q: %s", w.Code, w.Header().Get("Retry-After"), refused.Message)
			}
			_, known := writeBody(t, refusal(billing.ReserveInFlight, 1, billing.Account{}, false))
			if got, want := slices.Sorted(maps.Keys(meta)), slices.Sorted(maps.Keys(known)); !slices.Equal(got, want) {
				t.Errorf("fields %v, want those of every in-flight 402: %v", got, want)
			}
			r.held(r.estimate)
			r.end(first, 5_000)
			r.mustRun("req-3", r.estimate)
		})
	}
}

// A call that does not fit on its estimate either keeps its answer: waiting for
// the uncovered call alone would not help it.
func TestCallAboveTheBalanceNamesItsEstimate(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			r := newUncoveredRig(t, rig.ledger, testOrg)
			r.ledger.SetMicros(r.org, 2*r.estimate-1)
			first := r.mustRun("req-1", r.estimate)
			for i, tc := range []struct{ source, id string }{{models.LimitSourceInFlight, "req-2"}, {models.LimitSourceCredits, "req-3"}} {
				if i == 1 {
					r.end(first, r.estimate) // now too little is left even with nothing held
				}
				_, refused := r.call(tc.id)
				if refused == nil {
					t.Fatalf("%s ran", tc.id)
				}
				if _, meta := writeBody(t, refused); meta["limit_source"] != tc.source || meta["required_usd"] != billing.MicrosToUSD(r.estimate) {
					t.Errorf("%s: %v, want %s for %d", tc.id, meta, tc.source, r.estimate)
				}
			}
		})
	}
}

// Every way in which a call ends gives its place back.
func TestUncoveredCallGivesItsPlaceBack(t *testing.T) {
	const holdTTL = 2 * placeWait
	for _, rig := range orgLedgerRigs(t) {
		for name, end := range map[string]func(*uncoveredRig, *models.RequestContext){
			"a charge":                 func(r *uncoveredRig, rc *models.RequestContext) { r.end(rc, 5_000) },
			"an answer without a cost": func(r *uncoveredRig, rc *models.RequestContext) { r.end(rc, 0) },
			"no answer at all":         func(_ *uncoveredRig, rc *models.RequestContext) { rc.RunFinalizers() },
			"a void":                   func(r *uncoveredRig, rc *models.RequestContext) { r.g.plugin.Void(rc, "test") },
			"its hold expired":         func(*uncoveredRig, *models.RequestContext) { time.Sleep(holdTTL + 20*time.Millisecond) },
		} {
			t.Run(rig.name+"/"+name, func(t *testing.T) {
				r := newUncoveredRig(t, rig.ledger, testOrg+strings.ReplaceAll(name, " ", "-"))
				if name == "its hold expired" {
					s := r.g.plugin.settings
					s.HoldTTL = holdTTL
					r.g.plugin.SetSettings(s)
				}
				r.ledger.SetMicros(r.org, 10*r.estimate)
				first := r.mustRun("req-1-"+name, r.estimate)
				r.mustWait("req-2-" + name)
				end(r, first)
				r.mustRun("req-3-"+name, r.estimate)
				r.mustWait("req-4-" + name)
			})
		}
	}
}

// An attempt that the balance does not cover takes the place for a request that
// holds already, and its hold is added to the first one.
func TestUncoveredHopAddsItsHold(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			r := newUncoveredRig(t, rig.ledger, testOrg)
			r.ledger.SetMicros(r.org, 10*r.estimate)
			rc := r.request("req-1", `"hi"`)
			r.g.admit(t, rc)
			small := todaysHold(r.g, rc, 0)
			if rc.Billing.HoldMicros <= small {
				t.Fatalf("held %d: the first attempt is not covered", rc.Billing.HoldMicros)
			}
			rc.Request.Messages[0].Content = json.RawMessage(aFile)
			if ok, err := r.g.plugin.ReserveAdd(rc, rc.Provider, rc.Request.Model); !ok || err != nil {
				t.Fatal(ok, err)
			}
			if rc.Billing.HoldMicros != small+r.estimate {
				t.Errorf("the request holds %d for both attempts, want %d", rc.Billing.HoldMicros, small+r.estimate)
			}
			r.held(small + r.estimate)
			r.mustWait("req-2")
			rc.Request.Messages[0].Content = json.RawMessage(`"hi"`) // covered again, and the attempt before it can still be charged
			if ok, err := r.g.plugin.ReserveAdd(rc, rc.Provider, rc.Request.Model); !ok || err != nil {
				t.Fatal(ok, err)
			}
			r.mustWait("req-3")
			r.end(rc, 5_000)
			r.mustRun("req-4", r.estimate)
		})
	}
}

// Beside another uncovered call, a retry or a fallback that the balance does not
// cover is skipped. It runs when that call has ended.
func TestUncoveredHopWaitsForAnotherCall(t *testing.T) {
	const dear = "vendor/dear"
	for _, rig := range orgLedgerRigs(t) {
		for _, model := range []string{"anthropic/claude-sonnet-5.5", dear} {
			t.Run(rig.name+"/"+model, func(t *testing.T) {
				r := newUncoveredRig(t, rig.ledger, testOrg+model)
				r.g.plugin.SetPrices(func(_, m, _ string) (models.PriceCard, bool) {
					card := sonnet
					if m == dear {
						card.Prompt, card.Completion = 2*card.Prompt, 2*card.Completion
					}
					return card, true
				})
				r.ledger.SetMicros(r.org, r.bound+r.estimate+r.estimate/2)
				covered := r.mustRun("covered", r.bound)
				other := r.mustRun("other", r.estimate)
				if ok, err := r.g.plugin.ReserveAdd(covered, covered.Provider, model); ok || err != nil {
					t.Fatalf("beside the other call: ran %v, %v", ok, err)
				}
				r.held(r.bound + r.estimate)
				r.end(other, 0)
				if ok, err := r.g.plugin.ReserveAdd(covered, covered.Provider, model); !ok || err != nil {
					t.Fatalf("alone: ran %v, %v", ok, err)
				}
				r.held(covered.Billing.HoldMicros)
			})
		}
	}
}

// Calls at the same time: as many as the balance covers, and one more.
func TestParallelCallsRunOneUncovered(t *testing.T) {
	const calls, rounds = 40, 4
	for _, rig := range orgLedgerRigs(t) {
		for covered := range int64(3) {
			t.Run(fmt.Sprintf("%s/%d covered", rig.name, covered), func(t *testing.T) {
				for round := range rounds {
					r := newUncoveredRig(t, rig.ledger, fmt.Sprintf("%s-%d-%d", testOrg, covered, round))
					r.ledger.SetMicros(r.org, covered*r.bound+5*r.estimate)
					holds := make(chan int64, calls)
					start := make(chan struct{})
					for i := range calls {
						rc := r.request(fmt.Sprintf("req-%d-%d-%d", covered, round, i), aFile)
						go func() {
							<-start
							if refused := r.g.plugin.ProcessRequest(context.Background(), rc).Error; refused != nil {
								holds <- 0
								return
							}
							holds <- rc.Billing.HoldMicros
						}()
					}
					close(start)
					got := map[int64]int64{}
					for range calls {
						got[<-holds]++
					}
					if got[r.bound] != covered || got[r.estimate] != 1 || got[0] != calls-covered-1 {
						t.Fatalf("round %d: calls by hold %v, want %d at %d and one at %d", round, got, covered, r.bound, r.estimate)
					}
					r.held(covered*r.bound + r.estimate)
				}
			})
		}
	}
}

// A call that may not run uncovered at a large output limit runs at a smaller one
// that the balance covers.
func TestSmallerLimitThatIsCoveredRunsBesideAnUncoveredCall(t *testing.T) {
	const twoFiles = `[{"type":"file","file":{"file_data":"https://a.test/1.pdf"}},{"type":"file","file":{"file_data":"https://a.test/2.pdf"}}]`
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			r := newUncoveredRig(t, rig.ledger, testOrg)
			r.g.plugin.SetPrices(pricedAt(models.PriceCard{Prompt: 3e-6, Completion: 5e-6}))
			r.g.plugin.SetMaxOutput(func(string, string) int { return 64_000 })
			boundAt := func(limit int) int64 {
				org := r.org
				defer func() { r.org = org }()
				r.org += "-plenty"
				r.ledger.SetMicros(r.org, 1_000_000_000)
				rc := r.request(fmt.Sprintf("plenty-%d", limit), aFile)
				rc.Request.MaxTokens = &limit
				r.g.admit(t, rc)
				defer rc.RunFinalizers()
				return rc.Billing.HoldMicros
			}
			small, middle := boundAt(4_096), boundAt(16_384)
			other := r.request("other", twoFiles)
			free := (small + middle) / 2
			if estimate := todaysHold(r.g, r.request("probe", aFile), 16_384); estimate > free/balanceShare {
				t.Fatalf("an estimate of %d is not tried with %d free", estimate, free)
			}
			r.ledger.SetMicros(r.org, free+todaysHold(r.g, other, 0))
			r.g.admit(t, other)
			if a, err := r.ledger.Account(context.Background(), r.org); err != nil || a.AvailableMicros() != free {
				t.Fatalf("account %+v, %v; the other call is not held at its estimate", a, err)
			}
			rc := r.request("req-1", aFile)
			rc.Request.MaxTokens = nil
			r.g.admit(t, rc)
			if estimate := todaysHold(r.g, rc, 4_096); rc.Billing.OutputLimit != 4_096 || rc.Billing.HoldMicros < 2*estimate {
				t.Errorf("limit %d, held %d; want 4096, and more than the estimate of %d", rc.Billing.OutputLimit, rc.Billing.HoldMicros, estimate)
			}
		})
	}
}

// Only uncovered calls wait for each other: a covered one starts beside one.
func TestCoveredCallsRunBesideAnUncoveredOne(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			r := newUncoveredRig(t, rig.ledger, testOrg)
			r.ledger.SetMicros(r.org, 10*r.estimate)
			r.mustRun("req-1", r.estimate)
			for i := range 2 {
				r.g.admit(t, r.request(fmt.Sprintf("small-%d", i), `"hi"`))
			}
			// A managed tool holds its own price, through the same ledger.
			res, err := r.ledger.Reserve(context.Background(), r.org, "tool", 1_000, time.Minute, billing.ReserveNew)
			if err != nil || res.Status != billing.ReserveOK {
				t.Errorf("a tool: %+v, %v", res, err)
			}
			r.mustWait("req-2")
		})
	}
}

// The ledger of owned requests charges each attempt at its own hold. They neither
// take the place nor wait for it.
func TestOwnedCallsAreNotCountedAsUncovered(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			r := newUncoveredRig(t, rig.ledger, testOrg)
			r.ledger.SetMicros(r.org, 10*r.estimate)
			owned := func(id string) {
				t.Helper()
				rc := r.request(id, aFile)
				rc.Billing.OwnedRequired = true
				r.g.admit(t, rc)
				if !rc.Billing.OwnedRequest || rc.Billing.HoldMicros != r.estimate {
					t.Fatalf("%s: owned %v, held %d", id, rc.Billing.OwnedRequest, rc.Billing.HoldMicros)
				}
			}
			owned("owned-1")
			r.mustRun("req-1", r.estimate)
			owned("owned-2")
			r.mustWait("req-2")
		})
	}
}

// forEstimate picks a reserve for testOrg that asks for micros: the uncovered
// one, not the try at the bound before it.
func forEstimate(micros int64) func(string) bool { return carries(fmt.Sprint(micros)) }

// go-redis sends the reserve again after a broken connection. The place is taken
// once, by the call that asked for it.
func TestUncoveredHoldSentTwice(t *testing.T) {
	for _, hop := range []bool{false, true} {
		t.Run(fmt.Sprintf("a hop %v", hop), func(t *testing.T) {
			p, proxy := newLossyOrg(t, 0)
			r := newUncoveredRig(t, p.orgLedger, testOrg)
			r.ledger.SetMicros(r.org, 10*r.estimate)
			rc, want := r.request("req-1", aFile), r.estimate
			if hop {
				rc.Request.Messages[0].Content = json.RawMessage(`"hi"`)
				r.g.admit(t, rc)
				want = r.estimate - rc.Billing.HoldExcessMicros
				proxy.set(forEstimate(want), breakConnection, 1)
				want += rc.Billing.HoldMicros
				rc.Request.Messages[0].Content = json.RawMessage(aFile)
				if ok, err := r.g.plugin.ReserveAdd(rc, rc.Provider, rc.Request.Model); !ok || err != nil {
					t.Fatal(ok, err)
				}
			} else {
				proxy.set(forEstimate(want), breakConnection, 1)
				r.g.admit(t, rc)
			}
			if proxy.picked() != 1 || rc.Billing.HoldMicros != want {
				t.Fatalf("%d connections broken, the request holds %d, want %d", proxy.picked(), rc.Billing.HoldMicros, want)
			}
			r.held(want)
			r.mustWait("req-2")
			rc.RunFinalizers()
			r.held(0)
			r.mustRun("req-3", r.estimate)
		})
	}
}

// Redis took the hold and the gateway never heard of it: the place comes back with
// the hold, at the end of the call or, when Redis is away then, when the void is
// sent again.
func TestUncoveredHoldWithALostAnswerGivesItsPlaceBack(t *testing.T) {
	for _, away := range []bool{false, true} {
		t.Run(fmt.Sprintf("Redis away at the end %v", away), func(t *testing.T) {
			p, proxy := newLossyOrg(t, 0)
			r := newUncoveredRig(t, p.orgLedger, testOrg)
			r.ledger.SetMicros(r.org, 10*r.estimate)
			proxy.set(forEstimate(r.estimate), loseAnswer, 1)
			rc, refused := r.call("req-1")
			if refused == nil || refused.Status != http.StatusServiceUnavailable || proxy.picked() != 1 {
				t.Fatalf("%v, %d answers lost", refused, proxy.picked())
			}
			r.mustWait("req-2")
			if away {
				proxy.set(carries("void"), refuseWrite, 1)
			}
			rc.RunFinalizers()
			if away {
				r.mustWait("req-3")
				r.g.plugin.Drain(context.Background()) // as when the gateway stops
			}
			r.mustRun("req-4", r.estimate)
		})
	}
}
