package credits

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost/finalcosttest"
	"github.com/futureagi/agentcc-gateway/internal/billing/inclusive"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

const (
	lateText     = 40 // what the call is charged without a wait
	lateFallback = 315
	lateUpstream = 200 // what the provider tells
	lateFinal    = 210 // that with the markup
)

// lateBooker is a budget that keeps what it is told. As a real one does, it counts a call
// that is booked again only when it does not have it.
type lateBooker struct {
	kept   int
	booked []int64
	ids    map[string]bool
	fail   error
}

func (*lateBooker) Name() string { return "budget" }
func (*lateBooker) Booking(rc *models.RequestContext) (json.RawMessage, error) {
	return json.Marshal(rc.RequestID)
}

func (b *lateBooker) Keep(_ context.Context, booking json.RawMessage, ttl time.Duration) error {
	if string(booking) == `"req"` && ttl > 0 {
		b.kept++
	}
	return b.fail
}

func (b *lateBooker) Book(_ context.Context, id string, again bool, booking json.RawMessage, micros int64) error {
	if id != "late:req" && string(booking) == `"req"` {
		return errors.New("not the id of the call: " + id)
	}
	if string(booking) == `"req"` && !(again && b.ids[id]) {
		b.booked = append(b.booked, micros)
		b.ids = map[string]bool{id: true}
	}
	return b.fail
}

// brokenLedger is a ledger whose settle fails before it is done (fail, and again as
// often as more) or whose answer is lost (lose), and whose holds cannot be extended
// (keep).
type brokenLedger struct {
	billing.Ledger
	fail, lose, keep error
	more             int
}

func (l *brokenLedger) Settle(ctx context.Context, org, id string, s billing.Settlement) (billing.SettleResult, error) {
	if err := l.fail; err != nil {
		if l.more--; l.more < 0 {
			l.fail = nil
		}
		return billing.SettleResult{}, err
	}
	res, err := l.Ledger.Settle(ctx, org, id, s)
	if l.lose != nil {
		res, err, l.lose = billing.SettleResult{}, l.lose, nil
	}
	return res, err
}

func (l *brokenLedger) KeepWaiting(ctx context.Context, org, id string, ttl time.Duration) (bool, error) {
	if l.keep != nil {
		return false, l.keep
	}
	return l.Ledger.KeepWaiting(ctx, org, id, ttl)
}

// lateLab is a stopped stream on a gateway whose clock the test sets.
type lateLab struct {
	*managedGateway
	store  *finalcosttest.Store
	budget *lateBooker
	clock  time.Time
	cost   func() (int64, error)
	logged []int64
	rc     *models.RequestContext
}

func newLateLab(t *testing.T) *lateLab {
	t.Helper()
	return newLateLabOn(t, newManagedGateway(t, 1_000_000))
}

func newLateLabOn(t *testing.T, g *managedGateway) *lateLab {
	t.Helper()
	l := &lateLab{managedGateway: g, store: &finalcosttest.Store{}, budget: &lateBooker{}, clock: time.Unix(1_800_000_000, 0)}
	l.cost = func() (int64, error) { return lateUpstream, nil }
	l.plugin.SetLateCosts(LateCosts{
		Store: l.store, Limits: finalcost.Limits{Pending: 1, PendingPerOrg: 1}, Lookups: []time.Duration{2 * time.Second, time.Minute},
		Cost:    func(context.Context, finalcost.Record) (int64, error) { return l.cost() },
		Bookers: []finalcost.Booker{l.budget}, Now: func() time.Time { return l.clock },
		Payer: func(rc *models.RequestContext) (json.RawMessage, error) { return json.Marshal(rc.RequestID) },
		Log: func(_ context.Context, rec finalcost.Record, s billing.Settlement) error {
			if string(rec.Payer) == `"req"` {
				l.logged = append(l.logged, s.BilledMicros)
			}
			return errors.New("the log is down") // it changes nothing
		},
	})
	l.rc = stoppedRequest(t, l.managedGateway, "req", lateText, 1000, 700, lateFallback)
	t.Cleanup(l.rc.Release)
	return l
}

func (l *lateLab) lookAt(lookups []time.Duration) {
	late := *l.plugin.late
	late.Lookups = lookups
	l.plugin.SetLateCosts(late)
}

// costsNothing makes the call one that broke off before any text.
func (l *lateLab) costsNothing() {
	l.rc.UpdateAttempt(l.rc.AttemptsSnapshot()[0].AttemptID, func(a *models.Attempt) { a.CallerStopped, a.BilledCostMicros = false, 0 })
	l.rc.Billing.BilledMicros = 0
}

func (l *lateLab) end() { l.plugin.ProcessResponse(context.Background(), l.rc) }

// work lets the worker work, a lease and more between two steps, until no call waits.
func (l *lateLab) work(t *testing.T) {
	t.Helper()
	for range 50 {
		if len(l.store.Waiting()) == 0 {
			return
		}
		l.clock = l.clock.Add(40 * time.Second)
		l.plugin.LateCostWorker().Step(context.Background())
	}
	t.Fatal("the call still waits")
}

// once returns err the first time that op is op.
func once(want string, err error) func(string) error {
	return func(op string) error {
		if op != want || err == nil {
			return nil
		}
		first := err
		err = nil
		return first
	}
}

// Whatever fails, a call is charged once and no budget counts it twice. Its cost is
// logged at least once, and only when the request did not log it.
func TestLateCallIsSettledOnce(t *testing.T) {
	down := errors.New("down")
	for name, tc := range map[string]struct {
		broken func(*lateLab, *brokenLedger)
		atOnce bool // the request settled the call itself
		spent  int64
		booked []int64
	}{
		"nothing fails":                   {func(*lateLab, *brokenLedger) {}, false, lateFinal, []int64{lateFinal}},
		"the save fails":                  {func(l *lateLab, _ *brokenLedger) { l.store.Fail = once("save", down) }, true, lateText, nil},
		"the answer of the save is lost":  {func(l *lateLab, _ *brokenLedger) { l.store.Lose = once("save", down) }, true, lateText, nil},
		"the holds cannot live longer":    {func(l *lateLab, b *brokenLedger) { b.keep, l.budget.fail = down, down }, false, lateFinal, []int64{lateFinal}},
		"the claim is lost":               {func(l *lateLab, _ *brokenLedger) { l.store.Lose = once("claim", down) }, false, lateFinal, []int64{lateFinal}},
		"the decision is not saved":       {func(l *lateLab, _ *brokenLedger) { l.store.Fail = once("update", down) }, false, lateFinal, []int64{lateFinal}},
		"the answer to it is lost":        {func(l *lateLab, _ *brokenLedger) { l.store.Lose = once("update", down) }, false, lateFinal, []int64{lateFinal}},
		"the settlement fails":            {func(_ *lateLab, b *brokenLedger) { b.fail = down }, false, lateFinal, []int64{lateFinal}},
		"the settlement's answer is lost": {func(_ *lateLab, b *brokenLedger) { b.lose = down }, false, lateFinal, []int64{lateFinal}},
		"the settlement fails twice":      {func(_ *lateLab, b *brokenLedger) { b.fail, b.more = down, 1 }, false, lateFinal, []int64{lateFinal}},
		"the call is not removed":         {func(l *lateLab, _ *brokenLedger) { l.store.Fail = once("end", down) }, false, lateFinal, []int64{lateFinal}},
		"no cost": {func(l *lateLab, _ *brokenLedger) { l.cost = func() (int64, error) { return 0, inclusive.ErrNoCost } },
			false, lateFallback, []int64{lateFallback}},
	} {
		t.Run(name, func(t *testing.T) {
			l := newLateLab(t)
			broken := &brokenLedger{Ledger: l.plugin.OrgLedger().Ledger()}
			l.plugin.SetOrgLedger(NewOrgLedger(broken), true)
			tc.broken(l, broken)
			l.end()
			if l.rc.Billing.WaitsForCost == tc.atOnce {
				t.Fatalf("the call waits: %v, want %v", l.rc.Billing.WaitsForCost, !tc.atOnce)
			}
			if acct := l.account(t); !tc.atOnce && (acct.SpentMicros != 0 || acct.HeldMicros == 0) {
				t.Fatalf("spent %d, held %d while the call waits", acct.SpentMicros, acct.HeldMicros)
			}
			l.work(t)
			acct, recs := l.account(t), l.records(t)
			if acct.SpentMicros != tc.spent || acct.HeldMicros != 0 || len(recs) != 1 {
				t.Errorf("spent %d, held %d, %d records; want %d, 0 and 1", acct.SpentMicros, acct.HeldMicros, len(recs), tc.spent)
			}
			if !tc.atOnce && l.budget.kept < 2 {
				t.Errorf("the holds were extended %d times, want at the stop and with every claim", l.budget.kept)
			}
			if !slices.Equal(l.budget.booked, tc.booked) {
				t.Errorf("the budget counted %v, want %v", l.budget.booked, tc.booked)
			}
			logged := []int64{tc.spent}
			if tc.atOnce {
				logged = nil
			} else if name == "the call is not removed" {
				logged = []int64{tc.spent, tc.spent}
			}
			if !slices.Equal(l.logged, logged) {
				t.Errorf("logged %v, want %v", l.logged, logged)
			}
			for _, k := range []string{"cost", "cost_base", "cost_markup_percent", "usage_estimated"} {
				if v, ok := l.rc.Metadata[k]; ok != tc.atOnce {
					t.Errorf("the request's %s is %q, want one only when it was charged at once", k, v)
				}
			}
			if unpriced := l.rc.Metadata["cost_source"] == "unpriced" && l.rc.Billing.CostSource == models.CostSourceUnpriced; unpriced == tc.atOnce {
				t.Errorf("the request's cost source is %q and %q", l.rc.Metadata["cost_source"], l.rc.Billing.CostSource)
			}
		})
	}
}

// Redis runs the settlement, but the gateway does not get the answer: the connection
// breaks and go-redis sends the settlement again, or the answer takes longer than the
// gateway waits. Credits charge the call once and its budgets count it once.
func TestLateSettlementSentTwiceIsCountedOnce(t *testing.T) {
	for name, tc := range map[string]struct {
		noCost bool
		fault  fault
	}{
		"at the final cost":           {false, breakConnection},
		"a void":                      {true, breakConnection},
		"at the final cost, too late": {false, loseAnswer},
		"a void, too late":            {true, loseAnswer},
	} {
		t.Run(name, func(t *testing.T) {
			proxy, _, _ := newLossyRedis(t)
			g := newManagedGateway(t, 0)
			g.ledger = NewOrgLedger(redisstate.NewManagedCreditStore(proxy.client, newPrefix(t)))
			g.ledger.SetMicros(testOrg, 1_000_000)
			g.plugin.SetOrgLedger(g.ledger, true)
			l, want := newLateLabOn(t, g), int64(lateFinal)
			if tc.noCost {
				want = 0
				l.cost = func() (int64, error) { return 0, inclusive.ErrNoCost }
				l.costsNothing()
			}
			l.end()
			proxy.set(func(cmd string) bool { return strings.Contains(cmd, "\r\nlate") }, tc.fault, 1)
			l.work(t)
			if proxy.picked() != 1 {
				t.Fatalf("%d settlements were sent again, want 1", proxy.picked())
			}
			if acct := l.account(t); acct.SpentMicros != want || acct.HeldMicros != 0 {
				t.Errorf("spent %d, held %d; want %d and nothing held", acct.SpentMicros, acct.HeldMicros, want)
			}
			if !slices.Equal(l.budget.booked, []int64{want}) || !slices.Equal(l.logged, []int64{want}) {
				t.Errorf("the budget counted %v, logged %v; want %d once", l.budget.booked, l.logged, want)
			}
		})
	}
}

// A call whose save seems to fail is saved, and its request cannot settle it either. The
// worker charges it, and the request's own settlement, sent again later, changes nothing.
func TestCallThatOnlyTheWorkerCanSettle(t *testing.T) {
	down := errors.New("down")
	l := newLateLab(t)
	l.plugin.SetOrgLedger(NewOrgLedger(&brokenLedger{Ledger: l.plugin.OrgLedger().Ledger(), fail: down, more: 1}), true)
	l.store.Lose = once("save", down)
	l.end()
	if acct := l.account(t); acct.SpentMicros != 0 || acct.HeldMicros == 0 || l.rc.Billing.WaitsForCost {
		t.Fatalf("spent %d, held %d, waits %v; want an unsettled call of the request", acct.SpentMicros, acct.HeldMicros, l.rc.Billing.WaitsForCost)
	}
	l.work(t)
	q := l.plugin.settlementQueue()
	if q.PendingCount() != 1 {
		t.Error("the request's settlement is not sent again")
	}
	q.Flush(context.Background())
	if acct, recs := l.account(t), l.records(t); acct.SpentMicros != lateFinal || acct.HeldMicros != 0 || len(recs) != 1 {
		t.Errorf("spent %d, held %d, %d records; want %d once", acct.SpentMicros, acct.HeldMicros, len(recs), int64(lateFinal))
	}
	if !slices.Equal(l.budget.booked, []int64{lateFinal}) {
		t.Errorf("the worker counted %v", l.budget.booked)
	}
}

// When a worker settles a call whose save seemed to fail before its request does, the
// request leaves the call to the worker.
func TestWorkerSettlesBeforeTheRequest(t *testing.T) {
	for name, fallback := range map[string]bool{"at the final cost": false, "at the fallback": true} {
		t.Run(name, func(t *testing.T) {
			l := newLateLab(t)
			want := int64(lateFinal)
			if fallback {
				want = lateFallback
				l.cost = func() (int64, error) { return 0, inclusive.ErrNoCost }
			}
			l.store.Lose = once("save", errors.New("too slow"))
			slow := &slowSettle{Ledger: l.plugin.OrgLedger().Ledger()}
			slow.before = func() { l.work(t) }
			l.plugin.SetOrgLedger(NewOrgLedger(slow), true)
			l.end()
			acct, recs := l.account(t), l.records(t)
			if acct.SpentMicros != want || acct.HeldMicros != 0 || len(recs) != 1 || !slices.Equal(l.budget.booked, []int64{want}) {
				t.Errorf("spent %d, held %d, %d records, counted %v; want %d once", acct.SpentMicros, acct.HeldMicros, len(recs), l.budget.booked, want)
			}
			if !l.rc.Billing.WaitsForCost {
				t.Error("the later plugins count the call again")
			}
			if cost, ok := l.rc.Metadata["cost"]; ok || !slices.Equal(l.logged, []int64{want}) {
				t.Errorf("the worker logged %v and the request %q, want %d once", l.logged, cost, want)
			}
		})
	}
}

// slowSettle runs before in front of the first settlement.
type slowSettle struct {
	billing.Ledger
	before func()
}

func (l *slowSettle) Settle(ctx context.Context, org, id string, s billing.Settlement) (billing.SettleResult, error) {
	if before := l.before; before != nil {
		l.before = nil
		before()
	}
	return l.Ledger.Settle(ctx, org, id, s)
}

// No worker takes a call in the first two seconds, also with shorter lookups.
func TestFirstLookupLeavesTimeToTheRequest(t *testing.T) {
	l := newLateLab(t)
	l.lookAt([]time.Duration{time.Millisecond, time.Minute})
	asked := 0
	l.cost = func() (int64, error) { asked++; return lateUpstream, nil }
	l.end()
	for _, tc := range []struct {
		after time.Duration
		want  int
	}{{firstLookup - time.Millisecond, 0}, {time.Millisecond, 1}} {
		l.clock = l.clock.Add(tc.after)
		if l.plugin.LateCostWorker().Step(context.Background()); asked != tc.want {
			t.Fatalf("%d lookups %s later, want %d", asked, tc.after, tc.want)
		}
	}
}

// Each extension of a hold reaches past the next lookup by the normal time of a hold,
// also when the lookups are slow, and not much further.
func TestHoldLivesPastTheNextLookup(t *testing.T) {
	const slow = 10 * time.Second
	for name, tc := range map[string]struct {
		lookups []time.Duration
		longest time.Duration // between two lookups
	}{
		"the default":            {config.DefaultConfig().Managed.StoppedStreams.CostLookups, 5 * time.Minute},
		"a long wait at the end": {[]time.Duration{2 * time.Second, 5 * time.Second, config.MaxStoppedStreamWait}, config.MaxStoppedStreamWait},
	} {
		t.Run(name, func(t *testing.T) {
			l := newLateLab(t)
			l.cost = func() (int64, error) { l.clock = l.clock.Add(slow); return 0, errors.New("no answer") }
			l.lookAt(tc.lookups)
			normal := l.plugin.settings.holdTTL()
			var ends time.Time
			seen := &seenKeeps{Ledger: l.plugin.OrgLedger().Ledger()}
			seen.keep = func(ttl time.Duration) {
				if left := ends.Sub(l.clock); !ends.IsZero() && left < normal {
					t.Errorf("%s after the end the hold has only %s left", l.clock.Sub(time.Unix(1_800_000_000, 0)), left)
				}
				if most := normal + tc.longest; ttl > most {
					t.Errorf("a hold is extended by %s, want at most %s", ttl, most)
				}
				ends = l.clock.Add(ttl)
			}
			l.plugin.SetOrgLedger(NewOrgLedger(seen), true)
			l.end()
			for range 10_000 {
				if len(l.store.Waiting()) == 0 {
					return
				}
				l.clock = l.clock.Add(time.Second)
				l.plugin.LateCostWorker().Step(context.Background())
			}
			t.Fatal("the call still waits")
		})
	}
}

// seenKeeps tells keep how long each hold is extended.
type seenKeeps struct {
	billing.Ledger
	keep func(time.Duration)
}

func (l *seenKeeps) KeepWaiting(ctx context.Context, org, id string, ttl time.Duration) (bool, error) {
	l.keep(ttl)
	return l.Ledger.KeepWaiting(ctx, org, id, ttl)
}

// The end of the request leaves the hold of a call that waits alone.
func TestReleaseOfAWaitingCallKeepsItsHold(t *testing.T) {
	l := newLateLab(t)
	l.end()
	l.plugin.voidOnExit(l.rc, testOrg)
	if acct := l.account(t); acct.HeldMicros == 0 || len(l.records(t)) != 0 || l.budget.kept != 1 {
		t.Errorf("held %d, %d records, budget kept %d times", acct.HeldMicros, len(l.records(t)), l.budget.kept)
	}
}

// A call that cannot wait is settled when it ends.
func TestCallThatDoesNotWait(t *testing.T) {
	for name, change := range map[string]func(*lateLab){
		"as many wait as may": func(l *lateLab) { l.plugin.late.Limits.Pending = 0 },
		"no lookups":          func(l *lateLab) { l.plugin.late.Lookups = nil },
		"no store":            func(l *lateLab) { l.plugin.late = nil },
		"no payer for the log": func(l *lateLab) {
			l.plugin.late.Payer = func(*models.RequestContext) (json.RawMessage, error) { return nil, errors.New("no payer") }
		},
	} {
		t.Run(name, func(t *testing.T) {
			l := newLateLab(t)
			change(l)
			l.end()
			if acct := l.account(t); acct.SpentMicros != lateText || acct.HeldMicros != 0 || l.rc.Billing.WaitsForCost {
				t.Errorf("spent %d, held %d, waits %v; want %d at once", acct.SpentMicros, acct.HeldMicros, l.rc.Billing.WaitsForCost, lateText)
			}
		})
	}
}

// A call that cannot wait is logged with the reason, at most once a minute. One that waits,
// or whose organization has too many that wait, is not.
func TestCallThatCannotWaitIsLogged(t *testing.T) {
	var logs bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	defer slog.SetDefault(previous)
	l := newLateLab(t)
	stop := func(id string, store finalcost.Store, limits finalcost.Limits) string {
		logs.Reset()
		l.plugin.late.Store, l.plugin.late.Limits = store, limits
		rc := stoppedRequest(t, l.managedGateway, id, lateText, 1000, 700, lateFallback)
		defer rc.Release()
		l.plugin.ProcessResponse(context.Background(), rc)
		if text := logs.String(); strings.Contains(text, "does not wait") {
			return text
		}
		return ""
	}
	free, full, own := finalcost.Limits{Pending: 9, PendingPerOrg: 9}, finalcost.Limits{PendingPerOrg: 9}, finalcost.Limits{Pending: 9}
	broken := &finalcosttest.Store{Fail: func(string) error { return errors.New("the save is down") }}
	for i, tc := range []struct {
		after  time.Duration
		store  finalcost.Store
		limits finalcost.Limits
		want   string
	}{
		{0, l.store, free, ""},
		{0, l.store, own, ""},
		{0, l.store, full, finalcost.ErrFull.Error()},
		{time.Minute - 1, broken, free, ""},
		{1, broken, free, "the save is down"},
	} {
		l.clock = l.clock.Add(tc.after)
		if got := stop(fmt.Sprintf("req-%d", i), tc.store, tc.limits); (got == "") != (tc.want == "") || !strings.Contains(got, tc.want) {
			t.Errorf("call %d: logged %q, want %q", i, got, tc.want)
		}
	}
}

// A call that costs nothing when no cost comes is voided then.
func TestLateCallWithNoCostAndNoFallback(t *testing.T) {
	l := newLateLab(t)
	l.costsNothing()
	l.cost = func() (int64, error) { return 0, inclusive.ErrNoCost }
	l.end()
	l.work(t)
	if acct, recs := l.account(t), l.records(t); acct.SpentMicros != 0 || acct.HeldMicros != 0 || len(recs) != 1 || recs[0]["kind"] != "void" {
		t.Errorf("spent %d, held %d, records %v; want a void", acct.SpentMicros, acct.HeldMicros, recs)
	}
}

// Drain waits until the worker has stopped.
func TestDrainWaitsForTheLateCostWorker(t *testing.T) {
	l := newLateLab(t)
	ctx, stop := context.WithCancel(context.Background())
	l.plugin.StartLateCosts(ctx)
	limited, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	l.plugin.stopLateCosts(limited)
	if limited.Err() == nil {
		t.Fatal("it did not wait for a worker that runs")
	}
	stop()
	l.plugin.Drain(context.Background()) // returns, as the worker ends
}

// agedLedger answers a late settlement as if the first one were age ago, and lets pass
// before it answers.
type agedLedger struct {
	billing.Ledger
	age  time.Duration
	pass func()
}

func (l *agedLedger) Settle(ctx context.Context, org, id string, s billing.Settlement) (billing.SettleResult, error) {
	return l.end(l.Ledger.Settle(ctx, org, id, s))
}

func (l *agedLedger) Void(ctx context.Context, org, id string, s billing.Settlement) (billing.SettleResult, error) {
	return l.end(l.Ledger.Void(ctx, org, id, s))
}

func (l *agedLedger) end(res billing.SettleResult, err error) (billing.SettleResult, error) {
	if res.Late {
		res.LateAge = l.age
	}
	if l.pass != nil {
		l.pass()
	}
	return res, err
}

// The ledger charged a call for a gateway that stopped before it told the budgets. The next
// one tells them. After billing.LateBookingWindow a budget may have forgotten that it has
// the call, so nobody tells it then, and the log says so. The same goes for a gateway that
// stood still for so long after its own settlement.
func TestALateCallIsBookedForATimeAfterItsSettlement(t *testing.T) {
	const window = billing.LateBookingWindow
	for name, tc := range map[string]struct {
		settled bool // by a gateway that stopped
		age     time.Duration
		still   time.Duration
		booked  []int64
		free    bool
	}{
		"it cost nothing, and this one stood still for long": {false, 0, window + time.Second, nil, true},
		"another gateway settled it a moment ago":            {true, time.Second, 0, []int64{lateFinal}, false},
		"another gateway settled it an hour ago":             {true, window, 0, []int64{lateFinal}, false},
		"another gateway settled it long ago":                {true, window + time.Second, 0, nil, false},
		"this one stood still for a time":                    {false, 0, window, []int64{lateFinal}, false},
		"both, and together for long":                        {true, window / 2, window/2 + time.Second, nil, false},
		"this one stood still for long":                      {false, 0, window + time.Second, nil, false},
	} {
		t.Run(name, func(t *testing.T) {
			var logs bytes.Buffer
			previous := slog.Default()
			slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
			defer slog.SetDefault(previous)
			l := newLateLab(t)
			aged := &agedLedger{Ledger: l.plugin.OrgLedger().Ledger(), age: tc.age}
			l.plugin.SetOrgLedger(NewOrgLedger(aged), true)
			charged := int64(lateFinal)
			if tc.free {
				charged = 0
				l.cost = func() (int64, error) { return 0, inclusive.ErrNoCost }
				l.costsNothing()
			}
			l.end()
			if tc.settled {
				if _, err := aged.Ledger.Settle(context.Background(), testOrg, "req", billing.Settlement{OrgID: testOrg, RequestID: "req", BilledMicros: lateFinal, LateID: "stopped"}); err != nil {
					t.Fatal(err)
				}
			}
			aged.pass = func() { l.clock = l.clock.Add(tc.still) }
			l.work(t)
			if !slices.Equal(l.budget.booked, tc.booked) || !slices.Equal(l.logged, []int64{charged}) {
				t.Errorf("the budget counted %v, logged %v; want %v, and one entry", l.budget.booked, l.logged, tc.booked)
			}
			if said := strings.Contains(logs.String(), "a budget may not count a call"); said != (tc.booked == nil && !tc.free) {
				t.Errorf("the log says that the budget may miss it: %v\n%s", said, logs.String())
			}
			if acct := l.account(t); acct.SpentMicros != charged || acct.HeldMicros != 0 {
				t.Errorf("spent %d, held %d", acct.SpentMicros, acct.HeldMicros)
			}
		})
	}
}
