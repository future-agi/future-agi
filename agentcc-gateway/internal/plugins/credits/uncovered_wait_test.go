package credits

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"reflect"
	"slices"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// watchedLedger counts the holds that are asked for, and calls onWait with the
// number of refusals beside another uncovered call.
type watchedLedger struct {
	billing.Ledger
	reserves, waits atomic.Int64
	fail            error
	noBalance       atomic.Bool // the balance cannot be read
	reads           atomic.Int64
	onWait          func(n int64)
}

func (l *watchedLedger) Reserve(ctx context.Context, org, id string, micros int64, ttl time.Duration, mode billing.ReserveMode) (billing.ReserveResult, error) {
	l.reserves.Add(1)
	if l.fail != nil {
		return billing.ReserveResult{}, l.fail
	}
	res, err := l.Ledger.Reserve(ctx, org, id, micros, ttl, mode)
	if res.Status == billing.ReserveOneAtATime {
		if n := l.waits.Add(1); l.onWait != nil {
			l.onWait(n)
		}
	}
	return res, err
}

func (l *watchedLedger) Account(ctx context.Context, org string) (billing.Account, error) {
	l.reads.Add(1)
	if l.noBalance.Load() {
		return billing.Account{}, errors.New("down")
	}
	return l.Ledger.Account(ctx, org)
}

// watch puts a watchedLedger between r's plugin and its ledger.
func (r *uncoveredRig) watch() *watchedLedger {
	l := &watchedLedger{Ledger: r.ledger.Ledger()}
	r.g.plugin.SetOrgLedger(NewOrgLedger(l), true)
	return l
}

// aTry is the holds that one try of a call with an output limit asks for: the most
// that it can cost, then its estimate.
const aTry = 2

// The place comes free while a call waits. Then the call is the same as one that is
// alone from the start, on a balance for some estimates and on one that covers the
// most it can cost, but not beside the other call.
func TestCallThatWaitedIsTheSameAsOneThatDidNot(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		for _, limit := range []int{0, 1_000} {
			for name, balance := range map[string]func(*uncoveredRig) int64{
				"estimates": func(r *uncoveredRig) int64 { return 8 * r.estimate },
				"its most":  func(r *uncoveredRig) int64 { return r.bound + r.estimate/2 },
			} {
				name += map[int]string{0: ", no output limit"}[limit]
				t.Run(rig.name+"/"+name, func(t *testing.T) {
					start := func(r *uncoveredRig, id string) (*models.RequestContext, *models.APIError) {
						rc := r.request(id, aFile)
						rc.Request.MaxTokens = nil
						if limit > 0 {
							rc.Request.MaxTokens = &limit
						}
						return rc, r.g.plugin.ProcessRequest(context.Background(), rc).Error
					}
					r := newUncoveredRig(t, rig.ledger, testOrg+name)
					r.g.plugin.SetMaxOutput(func(string, string) int { return 64_000 })
					r.ledger.SetMicros(r.org, balance(r))
					alone, refused := start(r, "alone-"+name)
					if refused != nil {
						t.Fatal(refused)
					}
					want, wantHeaders := alone.Billing, alone.ResponseHeaders()
					wantBody, _ := json.Marshal(alone.Request)
					alone.RunFinalizers()

					// The other call takes the place on its estimate, whatever the balance.
					if res, err := r.ledger.Reserve(context.Background(), r.org, "other-"+name, r.estimate, time.Minute, billing.ReserveNewUncovered); err != nil || res.Status != billing.ReserveOK {
						t.Fatalf("%+v, %v", res, err)
					}
					l := r.watch()
					l.onWait = func(n int64) {
						if n == 3 {
							voidHold(t, r.ledger, r.org, "other-"+name)
						}
					}
					rc, refused := start(r, "waits-"+name)
					if refused != nil || l.waits.Load() < 3 {
						t.Fatalf("%v after %d refusals of the ledger", refused, l.waits.Load())
					}
					got := rc.Billing
					if got.HoldMicros != want.HoldMicros || got.HoldExcessMicros != want.HoldExcessMicros || got.OutputLimit != want.OutputLimit ||
						got.AttemptHoldMicros != want.AttemptHoldMicros || got.AttemptExcessMicros != want.AttemptExcessMicros ||
						*got.CreditsRemainingMicros != *want.CreditsRemainingMicros || got.BesideUncovered {
						t.Errorf("after the wait %+v\nalone %+v", got, want)
					}
					if !reflect.DeepEqual(got.ReservePrice, want.ReservePrice) {
						t.Errorf("price %+v, alone %+v", got.ReservePrice, want.ReservePrice)
					}
					if body, _ := json.Marshal(rc.Request); !bytes.Equal(body, wantBody) {
						t.Errorf("request %s\nalone %s", body, wantBody)
					}
					if h := rc.ResponseHeaders(); !slices.Equal(h, wantHeaders) {
						t.Errorf("headers %v, alone %v", h, wantHeaders)
					}
					r.held(want.HoldMicros)
				})
			}
		}
	}
}

// Only another uncovered call is waited for. Every other refusal is given at once.
func TestOnlyAnUncoveredCallIsWaitedFor(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		for _, tc := range []struct {
			name    string
			arrange func(r *uncoveredRig, l *watchedLedger)
			asked   int64
			status  int
		}{
			{"nothing left", func(r *uncoveredRig, _ *watchedLedger) { r.ledger.SetMicros(r.org, 0) }, aTry, http.StatusPaymentRequired},
			{"below its estimate", func(r *uncoveredRig, _ *watchedLedger) { r.ledger.SetMicros(r.org, r.estimate-1) }, aTry, http.StatusPaymentRequired},
			{"its estimate does not fit beside another call", func(r *uncoveredRig, _ *watchedLedger) {
				r.ledger.SetMicros(r.org, 2*r.estimate-1)
				r.mustRun("other-"+r.org, r.estimate)
			}, aTry, http.StatusPaymentRequired},
			{"no account", func(r *uncoveredRig, _ *watchedLedger) { r.org += "-unknown" }, 1, http.StatusServiceUnavailable},
			{"no ledger", func(_ *uncoveredRig, l *watchedLedger) { l.fail = errors.New("down") }, 1, http.StatusServiceUnavailable},
		} {
			t.Run(rig.name+"/"+tc.name, func(t *testing.T) {
				r := newUncoveredRig(t, rig.ledger, testOrg+tc.name)
				l := r.watch()
				tc.arrange(r, l)
				before := l.reserves.Load()
				_, refused := r.call("req-" + tc.name)
				if refused == nil || refused.Status != tc.status {
					t.Fatalf("%v, want %d", refused, tc.status)
				}
				if asked := l.reserves.Load() - before; asked != tc.asked {
					t.Errorf("asked for %d holds, want %d", asked, tc.asked)
				}
			})
		}
	}
}

// A ledger that fails during the wait ends it.
func TestWaitForAPlaceEndsWhenTheLedgerFails(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			r := newUncoveredRig(t, rig.ledger, testOrg)
			r.g.plugin.SetMaxOutput(func(string, string) int { return 64_000 })
			r.ledger.SetMicros(r.org, 10*r.estimate)
			r.mustRun("req-1", r.estimate)
			l := r.watch()
			l.onWait = func(int64) { l.noBalance.Store(true) }
			rc := r.request("req-2", aFile)
			rc.Request.MaxTokens = nil // the balance chooses its limit
			refused := r.g.plugin.ProcessRequest(context.Background(), rc).Error
			if refused == nil || refused.Status != http.StatusServiceUnavailable {
				t.Fatalf("%v, want a 503", refused)
			}
			if reads := l.reads.Load(); reads != 2 {
				t.Errorf("read the balance %d times, want 2: one for each try", reads)
			}
		})
	}
}

// The other call goes on: the caller gets its 402 after placeWait, and nothing of
// the credits is held for it.
func TestWaitForAPlaceEnds(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			r := newUncoveredRig(t, rig.ledger, testOrg)
			r.ledger.SetMicros(r.org, 10*r.estimate)
			r.mustRun("req-1", r.estimate)
			l := r.watch()
			start := time.Now()
			r.mustWait("req-2")
			if took := time.Since(start); took < placeWait/2 {
				t.Errorf("refused after %v", took)
			}
			if tries := l.reserves.Load() / aTry; tries < 3 || tries > int64(len(placeSteps)+1) {
				t.Errorf("%d tries, want at most %d", tries, len(placeSteps)+1)
			}
			r.held(r.estimate)
		})
	}
}

// A caller that leaves, and the time limit of a call, end the wait.
func TestWaitForAPlaceEndsWithItsCall(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		for _, name := range []string{"the caller left", "the time limit"} {
			t.Run(rig.name+"/"+name, func(t *testing.T) {
				r := newUncoveredRig(t, rig.ledger, testOrg+name)
				r.ledger.SetMicros(r.org, 10*r.estimate)
				r.mustRun("req-1-"+name, r.estimate)
				l := r.watch()
				ctx, cancel := context.WithCancel(context.Background())
				if name == "the time limit" {
					ctx, cancel = context.WithTimeout(context.Background(), 20*time.Millisecond)
				} else {
					l.onWait = func(int64) { cancel() }
				}
				defer cancel()
				rc := r.request("req-2-"+name, aFile)
				if refused := r.g.plugin.ProcessRequest(ctx, rc).Error; refused == nil {
					t.Fatal("the call ran")
				}
				if tries := l.reserves.Load() / aTry; tries > 3 || (tries != 1 && name == "the caller left") {
					t.Errorf("%d tries", tries)
				}
				r.held(r.estimate)
			})
		}
	}
}

// The time that the tries take counts too: a slow ledger, or a long prompt, does
// not make the wait longer.
func TestSlowTriesCountInTheWait(t *testing.T) {
	r := newUncoveredRig(t, NewOrgLedger(nil), testOrg)
	r.ledger.SetMicros(r.org, 10*r.estimate)
	r.mustRun("req-1", r.estimate)
	l := r.watch()
	l.onWait = func(int64) { time.Sleep(placeWait / 4) }
	r.mustWait("req-2")
	if tries := l.reserves.Load() / aTry; tries < 2 || tries > 4 {
		t.Errorf("%d tries, want 2 to 4", tries)
	}
}

func TestTryAgain(t *testing.T) {
	steps := []time.Duration{time.Millisecond, time.Millisecond, time.Millisecond}
	for _, tc := range []struct {
		name       string
		end        time.Duration
		done, want int
	}{
		{"never done: one try after each step", time.Minute, 0, 4},
		{"done at once", time.Minute, 1, 1},
		{"done later", time.Minute, 3, 3},
		{"no time for a step", 0, 0, 1},
	} {
		tries := 0
		tryAgain(context.Background(), time.Now().Add(tc.end), steps, func() bool {
			tries++
			return tries != tc.done
		})
		if tries != tc.want {
			t.Errorf("%s: %d tries, want %d", tc.name, tries, tc.want)
		}
	}
}
