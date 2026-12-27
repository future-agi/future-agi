package credits

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost/finalcosttest"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// markLedger ends a mark as the ledger in Redis does. down lets every end fail.
type markLedger struct {
	billing.Ledger
	marks *finalcosttest.Marks
	down  error
	lose  int // so many answers are lost
}

func (l *markLedger) end(res billing.SettleResult, err error, rec billing.Settlement) (billing.SettleResult, error) {
	if err == nil && rec.Marked {
		l.marks.Drop(rec.RequestID)
	}
	if err == nil && l.lose > 0 {
		l.lose--
		return billing.SettleResult{}, billing.ErrUnavailable
	}
	return res, err
}

func (l *markLedger) Settle(ctx context.Context, org, id string, rec billing.Settlement) (billing.SettleResult, error) {
	if l.down != nil {
		return billing.SettleResult{}, l.down
	}
	res, err := l.Ledger.Settle(ctx, org, id, rec)
	return l.end(res, err, rec)
}

func (l *markLedger) Void(ctx context.Context, org, id string, rec billing.Settlement) (billing.SettleResult, error) {
	if l.down != nil {
		return billing.SettleResult{}, l.down
	}
	res, err := l.Ledger.Void(ctx, org, id, rec)
	return l.end(res, err, rec)
}

// markLab is a request on a gateway that marks what it sends.
type markLab struct {
	*lateLab
	marks  *finalcosttest.Marks
	ledger *markLedger
	rc     *models.RequestContext
}

func newMarkLab(t *testing.T) *markLab {
	t.Helper()
	g := newManagedGateway(t, 1_000_000)
	marks := &finalcosttest.Marks{}
	ledger := &markLedger{Ledger: g.mem, marks: marks}
	g.ledger = NewOrgLedger(ledger)
	g.plugin.SetMaxCallTime(10 * time.Minute)
	g.plugin.SetOrgLedger(g.ledger, true)
	l := &markLab{lateLab: newLateLabOn(t, g), marks: marks, ledger: ledger}
	l.lateLab.rc.RunFinalizers() // not the call of this test
	late := *g.plugin.late
	late.Marks, late.Connections = marks, 4*maxMarkWrites
	g.plugin.SetLateCosts(late)
	l.rc = managedRequest("marked", 1_000)
	t.Cleanup(l.rc.Release)
	if res := g.plugin.ProcessRequest(context.Background(), l.rc); res.Error != nil {
		t.Fatal(res.Error)
	}
	return l
}

// attempt begins an attempt that is charged micros without an answer.
func (l *markLab) attempt(micros int64) (id string, sent func()) {
	l.rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: l.rc.Provider, Model: l.rc.Request.Model,
		CredentialType: models.CredentialManaged, Pricing: &models.AttemptPricing{HoldMicros: micros + 5, UnansweredMicros: &micros}})
	return latestAttempt(l.rc).AttemptID, l.plugin.BeforeSend(l.rc)
}

func (l *markLab) unanswered(id string) {
	l.rc.UpdateAttempt(id, func(a *models.Attempt) { a.DispatchedWithoutUsage = true })
}

// marked waits for the writes and returns what the call is charged by its mark, -1
// without one.
func (l *markLab) marked() int64 {
	if m := marked(l.rc); m != nil {
		m.writes.Wait()
	}
	if _, rec, ok := l.marks.Of("marked"); ok {
		return rec.Fallback.BilledMicros
	}
	return -1
}

func (l *markLab) want(t *testing.T, when string, micros int64) {
	t.Helper()
	if got := l.marked(); got != micros {
		t.Fatalf("%s the mark charges %d, want %d", when, got, micros)
	}
}

// later moves the clock and lets the worker work.
func (l *markLab) later(d time.Duration) {
	l.clock = l.clock.Add(d)
	for l.plugin.LateCostWorker().Step(context.Background()) {
	}
}

// The mark follows the attempts: an attempt that got an answer is taken out, one without
// an answer stays beside the next one.
func TestTheMarkIsWhatTheCallCostsWithoutAnAnswer(t *testing.T) {
	l := newMarkLab(t)
	_, sent := l.attempt(100)
	l.want(t, "before the call is sent", -1)
	sent()
	l.want(t, "when it is sent", 100)
	sent() // the adapter sends again
	l.want(t, "when it is sent again", 100)
	if n := l.marks.Puts(); n != 1 {
		t.Errorf("%d writes for one attempt", n)
	}
	l.plugin.NotCharged(l.rc)
	l.want(t, "after a refusal", 0)
	sent() // it is late
	l.want(t, "after a late send", 0)
	id, sent := l.attempt(200)
	sent()
	l.unanswered(id)
	l.want(t, "for the second attempt", 200)
	_, sent = l.attempt(40)
	sent()
	l.want(t, "for the second and the third attempt", 240)
	l.plugin.NotCharged(l.rc)
	l.want(t, "after the third attempt is refused", 200)
	m, rec, _ := l.marks.Of("marked")
	if got := m.Due.Sub(l.clock); got != 10*time.Minute+25*time.Hour {
		t.Errorf("it is due after %v", got)
	}
	if s := rec.Fallback; len(s.Attempts) != 3 || s.Attempts[1].BilledMicros != 200 || s.UpstreamMicros != 190 || s.MarkupMicros != 10 || !s.UsageEstimated {
		t.Errorf("the settlement of the mark: %+v", s)
	}
}

func TestTheMarkIsNeverAboveTheHold(t *testing.T) {
	l := newMarkLab(t)
	_, sent := l.attempt(l.rc.Billing.HoldMicros + 1_000)
	sent()
	l.want(t, "above the hold", l.rc.Billing.HoldMicros)
}

// What the call is not charged for has no mark: a call on the caller's own key, one
// without a hold, and one that has a durable record of its own.
func TestWhatHasNoMark(t *testing.T) {
	for name, change := range map[string]func(*markLab){
		"an own key": func(l *markLab) {
			l.rc.UpdateAttempt(latestAttempt(l.rc).AttemptID, func(a *models.Attempt) { a.CredentialType = models.CredentialBYOK })
		},
		"no hold":   func(l *markLab) { l.rc.Billing.Reserved = false },
		"owned":     func(l *markLab) { l.rc.Billing.OwnedRequest = true },
		"inclusive": func(l *markLab) { l.rc.Billing.InclusiveDispatched = true },
	} {
		t.Run(name, func(t *testing.T) {
			l := newMarkLab(t)
			l.attempt(100)
			change(l)
			if sent := l.plugin.BeforeSend(l.rc); sent != nil {
				t.Error("it is marked")
			}
			l.rc.Billing.OwnedRequest, l.rc.Billing.InclusiveDispatched = false, false
		})
	}
	t.Run("a fallback that is owned", func(t *testing.T) {
		l := newMarkLab(t)
		id, sent := l.attempt(100)
		sent()
		l.unanswered(id)
		l.rc.Billing.OwnedRequest = true
		l.attempt(50)
		l.want(t, "after the change", 0)
		l.rc.Billing.OwnedRequest = false
	})
}

// A call that ends by a panic is charged once, at once: at its price when the provider
// told the usage, else as a call without an answer. One that is not charged is voided.
func TestCallThatEndsWithoutASettlementIsCharged(t *testing.T) {
	down := errors.New("down")
	for name, tc := range map[string]struct {
		do     func(*testing.T, *markLab)
		at     time.Duration // when it is charged
		spent  int64
		logged int
	}{
		"sent":                 {func(_ *testing.T, l *markLab) { _, sent := l.attempt(100); sent() }, 0, 100, 1},
		"not sent":             {func(_ *testing.T, l *markLab) { l.attempt(100) }, 0, 0, 0},
		"refused":              {func(_ *testing.T, l *markLab) { _, sent := l.attempt(100); sent(); l.plugin.NotCharged(l.rc) }, 0, 0, 0},
		"answered":             {func(_ *testing.T, l *markLab) { l.answered(60) }, 0, 60, 1},
		"answered for nothing": {func(_ *testing.T, l *markLab) { l.answered(0) }, 0, 0, 0},
		"the price panics": {func(_ *testing.T, l *markLab) {
			l.answered(60)
			l.plugin.late.Price = func(*models.RequestContext) { panic("broken") }
		}, 0, 100, 1},
		"the last write fails": {func(_ *testing.T, l *markLab) {
			_, sent := l.attempt(100)
			sent()
			l.marked()
			l.marks.Before = func(finalcost.Mark) error { return down }
		}, 26 * time.Hour, 100, 1},
		"every write fails": {func(_ *testing.T, l *markLab) {
			_, sent := l.attempt(100)
			l.marks.Before = func(finalcost.Mark) error { return billing.ErrNotSent }
			sent()
		}, 0, 0, 0},
		"only the first write fails": {func(_ *testing.T, l *markLab) {
			_, sent := l.attempt(100)
			l.marks.Before = func(finalcost.Mark) error { return billing.ErrNotSent }
			sent()
			l.marked()
			l.marks.Before = nil
		}, 0, 100, 1},
	} {
		t.Run(name, func(t *testing.T) {
			l := newMarkLab(t)
			logged := 0
			l.plugin.late.Log = func(_ context.Context, rec finalcost.Record, _ billing.Settlement) error {
				if !rec.Unsettled {
					t.Error("it is logged as a call that waited")
				}
				logged++
				return nil
			}
			tc.do(t, l)
			l.rc.RunFinalizers()
			if charged := tc.spent > 0; l.rc.Billing.WaitsForCost != charged {
				t.Errorf("it is charged later: %v, want %v", !charged, charged)
			}
			l.later(0)
			if tc.at > 0 {
				if a := l.account(t); a.SpentMicros != 0 {
					t.Fatalf("charged %d before it is due", a.SpentMicros)
				}
				l.later(tc.at)
			}
			for range 3 {
				l.later(48 * time.Hour)
			}
			if a := l.account(t); a.SpentMicros != tc.spent || a.HeldMicros != 0 {
				t.Errorf("spent %d, held %d; want %d", a.SpentMicros, a.HeldMicros, tc.spent)
			}
			if logged != tc.logged {
				t.Errorf("logged %d times, want %d", logged, tc.logged)
			}
			l.want(t, "at the end", -1)
		})
	}
}

// answered ends an attempt whose answer costs micros, and leaves it to the exit.
func (l *markLab) answered(micros int64) {
	id, sent := l.attempt(100)
	sent()
	var usage models.Usage // as the provider told it
	_ = json.Unmarshal([]byte(`{"prompt_tokens":5,"completion_tokens":5,"total_tokens":10}`), &usage)
	l.rc.UpdateAttempt(id, func(a *models.Attempt) {
		a.Outcome, a.Usage = models.OutcomeSuccess, &usage
	})
	l.plugin.late.Price = func(rc *models.RequestContext) {
		rc.UpdateAttempt(id, func(a *models.Attempt) { a.Billable, a.BilledCostMicros = true, micros })
		rc.Billing.BilledMicros, rc.Billing.Charge.Finalized = micros, true
	}
}

// The real cost wins: a settlement or a void that fails is sent again for as long as the
// mark charges nothing, and the mark that is left over then charges and logs nothing.
func TestAFailedEndWinsOverTheMark(t *testing.T) {
	for _, void := range []bool{false, true} {
		t.Run(fmt.Sprintf("void %v", void), func(t *testing.T) {
			l := newMarkLab(t)
			logged := 0
			l.plugin.late.Log = func(context.Context, finalcost.Record, billing.Settlement) error { logged++; return nil }
			_, sent := l.attempt(100)
			sent()
			want := int64(70)
			if void {
				want = 0
			}
			l.rc.Billing.BilledMicros = want
			l.ledger.down = errors.New("down")
			l.plugin.ProcessResponse(context.Background(), l.rc)
			if l.want(t, "after the failed end", 100); l.account(t).SpentMicros != 0 {
				t.Fatal("it is charged")
			}
			l.ledger.down = nil
			l.later(25 * time.Hour)
			l.want(t, "before it is due", 100)
			l.plugin.ReplayPendingSettlements(context.Background())
			l.later(2 * time.Hour)
			if a := l.account(t); a.SpentMicros != want || a.HeldMicros != 0 || logged != 0 {
				t.Errorf("spent %d, held %d, logged %d; want %d, 0, 0", a.SpentMicros, a.HeldMicros, logged, want)
			}
			l.want(t, "at the end", -1)
		})
	}
}

// A charge whose answer is lost is made once and is in the request log. A call that
// waited for its cost and is settled is not logged again at what its mark charges.
func TestAChargeByTheMarkIsLogged(t *testing.T) {
	for name, tc := range map[string]struct {
		lose    int
		settled string // the LateID of a settlement before it
		logged  int
	}{
		"at once": {logged: 1}, "one answer lost": {lose: 1, logged: 1}, "both answers lost": {lose: 2, logged: 1},
		"after a call that waited": {settled: "waited"},
	} {
		t.Run(name, func(t *testing.T) {
			l := newMarkLab(t)
			logged := 0
			l.plugin.late.Log = func(context.Context, finalcost.Record, billing.Settlement) error { logged++; return nil }
			_, sent := l.attempt(100)
			sent()
			l.rc.RunFinalizers()
			if tc.settled != "" {
				if _, err := l.ledger.Settle(context.Background(), testOrg, "marked", billing.Settlement{OrgID: testOrg, RequestID: "marked", BilledMicros: 100, LateID: tc.settled}); err != nil {
					t.Fatal(err)
				}
			}
			l.ledger.lose = tc.lose
			l.later(0)
			l.later(time.Minute)
			if a := l.account(t); a.SpentMicros != 100 || a.HeldMicros != 0 || logged != tc.logged {
				t.Errorf("spent %d, held %d, logged %d times; want 100, 0, %d", a.SpentMicros, a.HeldMicros, logged, tc.logged)
			}
			l.want(t, "at the end", -1)
		})
	}
}

// The queues send a failed settlement and a failed void again until just before the mark
// charges the call.
func TestTheMarkIsDueAfterTheLastTryToEndTheCall(t *testing.T) {
	l := newMarkLab(t)
	if after := l.plugin.chargedByMarkAfter(); after < 10*time.Minute+billing.SettlementRetryMaxAge+markGrace || after >= finalcost.MaxAge {
		t.Errorf("due after %v", after)
	}
}

// A call never waits for its mark. Its end does, for as long as the write takes, so that
// no mark comes after the settlement.
func TestTheEndOfTheCallWaitsForItsMark(t *testing.T) {
	l := newMarkLab(t)
	written := make(chan struct{})
	l.marks.Before = func(finalcost.Mark) error { <-written; return nil }
	_, sent := l.attempt(100)
	sent()
	l.rc.Billing.BilledMicros = 70
	ended := make(chan struct{})
	go func() {
		defer close(ended)
		l.plugin.ProcessResponse(context.Background(), l.rc)
	}()
	select {
	case <-ended:
		t.Fatal("the call ended before its mark was written")
	case <-time.After(50 * time.Millisecond):
	}
	close(written)
	<-ended
	sent()
	if l.want(t, "at the end", -1); l.account(t).SpentMicros != 70 {
		t.Errorf("spent %d", l.account(t).SpentMicros)
	}
}

// A slow store has at most maxMarkWrites writes at the same time. The others wait beside
// their calls, and none is lost.
func TestASlowStoreGetsNoMoreMarks(t *testing.T) {
	l := newMarkLab(t)
	written := make(chan struct{})
	var running, most atomic.Int64
	l.marks.Before = func(finalcost.Mark) error {
		for n, old := running.Add(1), most.Load(); n > old && !most.CompareAndSwap(old, n); old = most.Load() {
		}
		<-written
		running.Add(-1)
		return nil
	}
	var calls []*models.RequestContext
	for i := range maxMarkWrites + 3 {
		rc := managedRequest(fmt.Sprint("slow-", i), 10)
		if res := l.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
			t.Fatal(res.Error)
		}
		one := &markLab{lateLab: l.lateLab, rc: rc}
		_, sent := one.attempt(1)
		sent()
		calls = append(calls, rc)
	}
	l.plugin.NotCharged(calls[0])
	for end := time.Now().Add(5 * time.Second); running.Load() < maxMarkWrites && time.Now().Before(end); {
		time.Sleep(time.Millisecond)
	}
	time.Sleep(20 * time.Millisecond)
	if n := most.Load(); n != maxMarkWrites {
		t.Errorf("%d marks are written at the same time, want %d", n, maxMarkWrites)
	}
	close(written)
	var ends sync.WaitGroup
	for _, rc := range calls {
		ends.Go(func() { marked(rc).writes.Wait() })
	}
	ends.Wait()
	if n := l.marks.Puts(); n != len(calls)+1 {
		t.Errorf("%d marks are written, want %d", n, len(calls)+1)
	}
	if _, rec, ok := l.marks.Of("slow-0"); !ok || rec.Fallback.BilledMicros != 0 {
		t.Errorf("the refused call is still charged %d", rec.Fallback.BilledMicros)
	}
	for _, rc := range calls {
		rc.Release()
	}
}

func TestMarksGetAQuarterOfTheConnections(t *testing.T) {
	for connections, want := range map[int]int{0: 1, 1: 1, 7: 1, 10: 2, 40: 10, 64: maxMarkWrites, 500: maxMarkWrites} {
		if got := markPlaces(connections); got != want {
			t.Errorf("%d marks are written at the same time with %d connections, want %d", got, connections, want)
		}
	}
}

// Marks that Redis is slow to take leave connections to the holds.
func TestAHoldGetsAConnectionBesideSlowMarks(t *testing.T) {
	proxy, _, _ := newLossyRedis(t)
	client := proxy.client
	if n := client.PoolSize(); n != 10 {
		t.Fatalf("the pool has %d connections, want 10", n)
	}
	l := newMarkLab(t)
	late := *l.plugin.late
	late.Connections = client.PoolSize()
	l.plugin.SetLateCosts(late)
	ledger := NewOrgLedger(redisstate.NewManagedCreditStore(client, fmt.Sprintf("test:slow-marks:%d:", time.Now().UnixNano())))
	ledger.SetMicros(testOrg, 1_000_000)
	l.plugin.SetOrgLedger(ledger, true)
	never := fmt.Sprintf("test:slow-marks:%d:never", time.Now().UnixNano())
	var busy atomic.Int64
	l.marks.Before = func(finalcost.Mark) error {
		busy.Add(1)
		return client.Redis().BLPop(context.Background(), 3*time.Second, never).Err() // it keeps its connection
	}
	m := &callMark{ended: make(chan struct{})}
	m.mu.Lock()
	for range 3 * maxMarkWrites {
		l.plugin.write(m, finalcost.Mark{HoldID: "slow"})
	}
	m.mu.Unlock()
	places := int64(cap(l.plugin.markWrites))
	for end := time.Now().Add(2 * time.Second); busy.Load() < places && time.Now().Before(end); {
		time.Sleep(time.Millisecond)
	}
	time.Sleep(20 * time.Millisecond) // each has its connection
	if _, status := orgCall(l.plugin, "beside"); status != http.StatusOK {
		t.Errorf("a hold beside %d slow marks: HTTP %d", busy.Load(), status)
	}
	close(m.ended)
	for range places {
		client.Redis().LPush(context.Background(), never, 1)
	}
	m.writes.Wait()
}

// The end of a refused call does not wait for the writes of other calls. The void ends the
// mark that nobody took the call out of.
func TestTheEndOfARefusedCallWaitsForNoOther(t *testing.T) {
	l := newMarkLab(t)
	_, sent := l.attempt(100)
	sent()
	l.want(t, "while it runs", 100)
	for range maxMarkWrites {
		l.plugin.markWrites <- struct{}{} // of other calls, on a store that hangs
	}
	l.plugin.NotCharged(l.rc)
	ended := make(chan struct{})
	go func() {
		defer close(ended)
		l.rc.RunFinalizers()
	}()
	select {
	case <-ended:
	case <-time.After(5 * time.Second):
		t.Fatal("the end of the call waits for a place")
	}
	if l.want(t, "at the end", -1); l.account(t).SpentMicros != 0 || l.account(t).HeldMicros != 0 {
		t.Errorf("the refused call: %+v", l.account(t))
	}
	if n := l.marks.Puts(); n != 1 {
		t.Errorf("%d marks are written, want 1", n)
	}
}

// The clone of a request, such as a job's, does not share the mark of the hold.
func TestACloneHasNoMark(t *testing.T) {
	l := newMarkLab(t)
	_, sent := l.attempt(100)
	sent()
	if l.rc.Billing.Clone().Mark != nil {
		t.Error("the clone has the mark")
	}
}
