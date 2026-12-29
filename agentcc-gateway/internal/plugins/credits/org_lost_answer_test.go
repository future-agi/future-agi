package credits

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// isOrgHold picks RESERVE for testOrg in mode ("new" or "add").
func isOrgHold(mode string) func(string) bool { return carries(mode) }

// newLossyOrg is an organization's credits in a Redis behind a lossyRedis.
func newLossyOrg(t *testing.T, granted int64) (*Plugin, *lossyRedis) {
	t.Helper()
	proxy, _, _ := newLossyRedis(t)
	g := newManagedGateway(t, 0)
	ledger := NewOrgLedger(redisstate.NewManagedCreditStore(proxy.client, fmt.Sprintf("test:lost-org:%s:%d:", t.Name(), time.Now().UnixNano())))
	ledger.SetMicros(testOrg, granted)
	g.plugin.SetOrgLedger(ledger, true)
	return g.plugin, proxy
}

func orgHeld(t *testing.T, p *Plugin) int64 {
	t.Helper()
	a, err := p.orgLedger.Account(context.Background(), testOrg)
	if err != nil {
		t.Fatal(err)
	}
	return a.HeldMicros
}

// The attempt that runs holds the most that it can cost, 625 input and 1,000
// output tokens. An ended one keeps its estimate, 10 input and 1,000 output tokens.
const orgHold, orgEstimate = 17_719, 15_782

func orgCall(p *Plugin, id string) (*models.RequestContext, int) {
	rc := managedRequest(id, 1_000)
	if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
		return rc, res.Error.Status
	}
	return rc, http.StatusOK
}

func TestFallbackHopSentTwiceIsHeldOnce(t *testing.T) {
	p, proxy := newLossyOrg(t, 50_000)
	rc, status := orgCall(p, "req-1")
	if status != http.StatusOK || orgHeld(t, p) != orgHold {
		t.Fatalf("HTTP %d, %d held", status, orgHeld(t, p))
	}
	proxy.set(isOrgHold("add"), breakConnection, 1)
	ok, err := p.ReserveAdd(rc, "openrouter", "anthropic/claude-sonnet-5.5")
	if !ok || err != nil || proxy.picked() != 1 {
		t.Fatalf("hop %v, %v, %d connections broken", ok, err, proxy.picked())
	}
	const both = orgEstimate + orgHold
	if got := orgHeld(t, p); got != both {
		t.Errorf("%d held for two attempts, want %d", got, both)
	}
	other, status := orgCall(p, "req-2")
	if status != http.StatusOK {
		t.Errorf("another call: HTTP %d with %d free for an estimate of %d", status, 50_000-both, orgEstimate)
	}
	other.Release()
	rc.Release()
	if got := orgHeld(t, p); got != 0 {
		t.Errorf("%d still held after both calls", got)
	}
}

// carries picks a command for testOrg that has word as one of its arguments.
func carries(word string) func(string) bool {
	return func(cmd string) bool {
		return strings.Contains(cmd, "{"+testOrg+"}") && strings.Contains(cmd, "\r\n"+word+"\r\n")
	}
}

// The gateway never heard that Redis took the call's first hold. The call gets
// its 503, and the hold ends with it.
func TestOrgHoldWithALostAnswerEndsWithItsCall(t *testing.T) {
	for _, tc := range []struct {
		name string
		pick string
		held int64
		hold func(p *Plugin, rc *models.RequestContext) bool
	}{
		{"the first attempt", "new", orgHold, func(p *Plugin, rc *models.RequestContext) bool {
			res := p.ProcessRequest(context.Background(), rc)
			return res.Error != nil && res.Error.Status == http.StatusServiceUnavailable
		}},
		// The attempts before it ran on the org's own key and held nothing.
		{"a fallback hop", "add", orgHold, func(p *Plugin, rc *models.RequestContext) bool {
			ok, err := p.ReserveAdd(rc, rc.Provider, rc.Request.Model)
			return !ok && err != nil
		}},
		{"an owned attempt", "req-1.1", orgEstimate, func(p *Plugin, rc *models.RequestContext) bool {
			rc.Billing.OwnedRequired = true
			res := p.ProcessRequest(context.Background(), rc)
			return res.Error != nil && res.Error.Status == http.StatusServiceUnavailable
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, proxy := newLossyOrg(t, 20_000)
			proxy.set(carries(tc.pick), loseAnswer, 1)
			rc := managedRequest("req-1", 1_000)
			if refused := tc.hold(p, rc); !refused || proxy.picked() != 1 || orgHeld(t, p) != tc.held {
				t.Fatalf("refused %v, %d answers lost, %d held", refused, proxy.picked(), orgHeld(t, p))
			}
			rc.Release()
			if got := orgHeld(t, p); got != 0 {
				t.Errorf("%d still held after the call", got)
			}
			next, status := orgCall(p, "req-2")
			if status != http.StatusOK {
				t.Errorf("the next call: HTTP %d with nothing spent of 20,000", status)
			}
			next.Release()
		})
	}
}

// Redis is still away when the call ends: the void is sent again, by the loop
// or when the gateway stops.
func TestVoidThatFailsIsSentAgain(t *testing.T) {
	ctx := context.Background()
	for name, send := range map[string]func(*Plugin){
		"the loop": func(p *Plugin) {
			p.StartSettlementReplay(ctx)
			defer p.StopSettlementReplay()
			for end := time.Now().Add(15 * time.Second); p.voidQueue().PendingCount() > 0 && time.Now().Before(end); {
				time.Sleep(10 * time.Millisecond)
			}
		},
		"shutdown": func(p *Plugin) { p.Drain(ctx) },
	} {
		t.Run(name, func(t *testing.T) {
			p, proxy := newLossyOrg(t, 20_000)
			spool, err := billing.NewFileSettlementSpool(t.TempDir())
			if err != nil {
				t.Fatal(err)
			}
			p.SetSettlementStore(spool)
			proxy.set(isOrgHold("new"), loseAnswer, 1)
			rc, _ := orgCall(p, "req-1")
			proxy.set(carries("void"), refuseWrite, 1)
			rc.Release()
			if got := orgHeld(t, p); got != orgHold || proxy.picked() != 1 {
				t.Fatalf("%d held, %d voids refused", got, proxy.picked())
			}
			// A gateway settles what it reads there as a spend.
			if spooled, err := spool.LoadAll(ctx); err != nil || len(spooled) != 0 {
				t.Errorf("%d voids beside the spooled settlements, %v", len(spooled), err)
			}
			send(p)
			if left := p.voidQueue().PendingCount(); left != 0 {
				t.Errorf("%d voids still wait", left)
			}
			if a, err := p.orgLedger.Account(ctx, testOrg); err != nil || a.HeldMicros != 0 || a.SpentMicros != 0 {
				t.Errorf("account %+v, %v; want nothing held or spent", a, err)
			}
		})
	}
}

// A charge ends its hold and a void of 0 does not cost anybody, so at shutdown
// no void goes before a charge that waits.
func TestShutdownSendsNoVoidBeforeACharge(t *testing.T) {
	ctx := context.Background()
	p, proxy := newLossyOrg(t, 50_000)
	proxy.set(isOrgHold("new"), loseAnswer, 1)
	lost, _ := orgCall(p, "req-1")
	proxy.set(carries("void"), refuseWrite, 1)
	lost.Release()
	rc, _ := orgCall(p, "req-2")
	rc.Billing.BilledMicros = 5_000
	proxy.set(carries("spend"), refuseWrite, 3) // sent twice when the call ends, then once by the first Drain
	p.ProcessResponse(ctx, rc)
	rc.Release()
	for i, want := range []int{1, 0} {
		p.Drain(ctx)
		if spends, voids := p.PendingSettlementCount(), p.voidQueue().PendingCount(); spends != want || voids != want {
			t.Errorf("after Drain %d: %d charges and %d voids wait, want %d of each", i+1, spends, voids, want)
		}
	}
}

// A void waits no longer than its hold can live.
func TestVoidIsDroppedWhenItsHoldHasEnded(t *testing.T) {
	p, proxy := newLossyOrg(t, 20_000)
	s := p.settings
	s.HoldTTL = 50 * time.Millisecond
	p.SetSettings(s)
	p.SetOrgLedger(p.orgLedger, true)
	proxy.set(carries("void"), refuseWrite, 100)
	p.voidQueue().Enqueue(testOrg, "req-1", billing.Settlement{OrgID: testOrg, RequestID: "req-1"}, billing.ErrUnavailable)
	if left := p.voidQueue().Flush(context.Background()); left != 1 {
		t.Fatalf("%d voids wait, want 1", left)
	}
	time.Sleep(60 * time.Millisecond)
	if left := p.voidQueue().Flush(context.Background()); left != 0 {
		t.Errorf("%d voids wait after the hold's end", left)
	}
}

// The void of a call with a mark waits as a settlement does: after its hold's end, and in
// the next gateway, which reads it from its file. An older gateway settles it at 0.
func TestVoidOfAMarkedCallOutlivesItsHoldAndItsGateway(t *testing.T) {
	bg := context.Background()
	for name, tc := range map[string]struct {
		older, expired bool
		kind           string
	}{
		"the next gateway":               {kind: billing.KindVoid},
		"the next gateway, hold expired": {kind: billing.KindVoid, expired: true},
		"an older gateway":               {kind: billing.KindSpend, older: true},
		"an older gateway, hold expired": {kind: billing.KindSpend, older: true, expired: true},
	} {
		t.Run(name, func(t *testing.T) {
			proxy, _, _ := newLossyRedis(t)
			prefix := fmt.Sprintf("test:marked-void:%d:", time.Now().UnixNano())
			ledger := NewOrgLedger(redisstate.NewManagedCreditStore(proxy.client, prefix))
			ledger.SetMicros(testOrg, 20_000)
			p := newManagedGateway(t, 0).plugin
			if tc.expired {
				s := p.settings
				s.HoldTTL = 50 * time.Millisecond
				p.SetSettings(s)
			}
			dir := t.TempDir()
			spool, err := billing.NewFileSettlementSpool(dir)
			if err != nil {
				t.Fatal(err)
			}
			p.SetSettlementStore(spool)
			p.SetOrgLedger(ledger, true)
			rc, status := orgCall(p, "req-1")
			if status != http.StatusOK {
				t.Fatalf("HTTP %d", status)
			}
			marks := redisstate.NewCallMarkStore(proxy.client, prefix)
			record := fmt.Appendf(nil, `{"version":%d,"org_id":%q,"hold_id":"req-1","fallback":{"BilledMicros":100}}`, finalcost.RecordVersion, testOrg)
			due := time.Now().Add(time.Hour)
			if err := marks.Put(bg, finalcost.Mark{OrgID: testOrg, HoldID: "req-1", Record: record, Due: due, Number: 1}); err != nil {
				t.Fatal(err)
			}
			rc.Billing.Mark = &callMark{ended: make(chan struct{}), stored: true}
			rc.Billing.UpstreamMicros, rc.Billing.BilledMicros = 90, 100
			proxy.set(carries("void"), refuseWrite, 100)
			p.void(rc, testOrg, "test")
			if spends, voids := p.PendingSettlementCount(), p.voidQueue().PendingCount(); spends != 1 || voids != 0 {
				t.Fatalf("%d wait as settlements and %d as voids, want 1 and 0", spends, voids)
			}
			proxy.set(carries("void"), refuseWrite, 0)
			if tc.expired {
				time.Sleep(60 * time.Millisecond)
			}

			var replayer billing.SettlementReplayer = settlementReplayer{ledger}
			if tc.older {
				replayer = ledger
			}
			next := billing.NewSettlementRetryQueue(replayer, billing.SettlementRetryOptions{Store: spool})
			if err := next.Load(bg); err != nil || next.PendingCount() != 1 {
				t.Fatalf("the next gateway has %d (%v), want 1", next.PendingCount(), err)
			}
			if left := next.Flush(bg); left != 0 {
				t.Fatalf("%d wait after the replay", left)
			}
			if files, err := spool.LoadAll(bg); err != nil || len(files) != 0 {
				t.Errorf("%d files left (%v)", len(files), err)
			}
			if a, err := ledger.Account(bg, testOrg); err != nil || a.SpentMicros != 0 || a.HeldMicros != 0 {
				t.Errorf("account %+v (%v)", a, err)
			}
			out, err := proxy.client.Redis().XRange(bg, prefix+"mc:{"+testOrg+"}:outbox", "-", "+").Result()
			if err != nil || len(out) != 1 || out[0].Values["kind"] != tc.kind || out[0].Values["billed_micros"] != "0" || out[0].Values["upstream_micros"] != "0" {
				t.Errorf("records %+v (%v), want one %s of 0", out, err, tc.kind)
			}
			if left, err := marks.Claim(bg, due.Add(time.Minute), due.Add(time.Hour)); err != nil || left != nil {
				t.Errorf("a mark is left: %+v (%v)", left, err)
			}
			late, err := ledger.Settle(bg, testOrg, "req-1", billing.Settlement{OrgID: testOrg, RequestID: "req-1", BilledMicros: 100})
			if a, _ := ledger.Account(bg, testOrg); err != nil || late.Applied || a.SpentMicros != 0 {
				t.Errorf("a later charge: %+v (%v), account %+v", late, err, a)
			}
		})
	}
}

// The void of a call with a mark waits as long as a settlement also when many wait: its
// call is charged without it.
func TestVoidOfAMarkedCallWaitsBesideManySettlements(t *testing.T) {
	p, proxy := newLossyOrg(t, 20_000)
	rc, status := orgCall(p, "req-1")
	if status != http.StatusOK {
		t.Fatalf("HTTP %d", status)
	}
	for i := range maxWaitingVoids / 2 {
		p.settlementQueue().Enqueue(testOrg, fmt.Sprintf("other-%d", i), billing.Settlement{}, billing.ErrUnavailable)
	}
	proxy.set(carries("void"), refuseWrite, 100)
	rc.Billing.Mark, rc.Billing.HoldUnconfirmed = &callMark{ended: make(chan struct{}), stored: true}, true
	p.void(rc, testOrg, "test")
	if spends, voids := p.PendingSettlementCount(), p.voidQueue().PendingCount(); spends != maxWaitingVoids/2+1 || voids != 0 {
		t.Errorf("%d wait as settlements and %d as voids, want %d and 0", spends, voids, maxWaitingVoids/2+1)
	}
}

// A void of a hold that may not exist does not wait when half of the queue is
// full. The void of a hold that exists still does.
func TestUnconfirmedVoidsDoNotFillTheQueue(t *testing.T) {
	p, proxy := newLossyOrg(t, 20_000)
	proxy.set(carries("void"), refuseWrite, 100)
	for i := range maxWaitingVoids / 2 {
		p.voidQueue().Enqueue(testOrg, fmt.Sprintf("req-%d", i), billing.Settlement{}, billing.ErrUnavailable)
	}
	for _, unconfirmed := range []bool{true, false} {
		rc := managedRequest(fmt.Sprintf("unconfirmed-%t", unconfirmed), 1_000)
		rc.Billing.HoldUnconfirmed = unconfirmed
		before := p.voidQueue().PendingCount()
		p.void(rc, testOrg, "test")
		if queued := p.voidQueue().PendingCount() > before; queued == unconfirmed {
			t.Errorf("unconfirmed %t: queued %t", unconfirmed, queued)
		}
	}
}

// While the breaker is open nothing is sent, so there is no hold to void.
func TestHoldThatWasNotSentIsNotVoided(t *testing.T) {
	ctx := context.Background()
	for name, hold := range map[string]func(*Plugin, *models.RequestContext) bool{
		"the first attempt": func(p *Plugin, rc *models.RequestContext) bool { return p.ProcessRequest(ctx, rc).Error != nil },
		"a fallback hop": func(p *Plugin, rc *models.RequestContext) bool {
			ok, err := p.ReserveAdd(rc, rc.Provider, rc.Request.Model)
			return !ok && err != nil
		},
	} {
		t.Run(name, func(t *testing.T) {
			p, proxy := newLossyOrg(t, 20_000)
			proxy.set(func(string) bool { return true }, breakConnection, 1_000)
			for i := 0; proxy.client.Available(); i++ {
				if i == 100 {
					t.Fatal("the breaker did not open")
				}
				_, _ = p.orgLedger.Account(ctx, testOrg)
			}
			// A call reads the ledger before its hold, and that read fails too. Here
			// the breaker opens between the two.
			p.orgLedger = NewOrgLedger(struct{ billing.Ledger }{p.orgLedger.Ledger()})
			rc := managedRequest("req-1", 1_000)
			if !hold(p, rc) {
				t.Fatal("a call ran without a hold")
			}
			rc.Release()
			if n := p.voidQueue().PendingCount(); n != 0 {
				t.Errorf("%d voids wait for a hold that was not sent", n)
			}
		})
	}
}

// go-redis sends a command again after a broken connection. The first one can
// take the hold and the second can be refused, so an error reply does not say
// that nothing is held.
func TestHoldIsVoidedWhenOnlyItsSecondSendIsRefused(t *testing.T) {
	p, proxy := newLossyOrg(t, 20_000)
	proxy.set(isOrgHold("new"), breakThenLoading, 100)
	rc, status := orgCall(p, "req-1")
	if status != http.StatusServiceUnavailable || proxy.picked() < 2 || orgHeld(t, p) != orgHold {
		t.Fatalf("HTTP %d, %d sends picked, %d held", status, proxy.picked(), orgHeld(t, p))
	}
	rc.Release()
	if got := orgHeld(t, p); got != 0 {
		t.Errorf("%d still held after the call", got)
	}
}

// Hop 1's hold is lost, so hop 1 is skipped. Hop 2 takes its own hold, and the
// charge at the end gives all of it back.
func TestLostHopHoldIsNotTheNextHops(t *testing.T) {
	for _, first := range []bool{true, false} {
		t.Run(fmt.Sprintf("a hold before them %v", first), func(t *testing.T) {
			p, proxy := newLossyOrg(t, 100_000)
			rc, want := managedRequest("req-1", 1_000), int64(2*orgHold)
			defer rc.Release()
			if first {
				if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
					t.Fatal(res.Error)
				}
				want = orgHold + 2*orgEstimate // each hop uses what the first attempt held above its estimate
			}
			proxy.set(isOrgHold("add"), loseAnswer, 1)
			if ok, err := p.ReserveAdd(rc, rc.Provider, rc.Request.Model); ok || err == nil || proxy.picked() != 1 {
				t.Fatalf("hop 1: %v, %v", ok, err)
			}
			if ok, err := p.ReserveAdd(rc, rc.Provider, rc.Request.Model); !ok || err != nil {
				t.Fatalf("hop 2: %v, %v", ok, err)
			}
			if got := orgHeld(t, p); got != want {
				t.Errorf("%d held, want %d", got, want)
			}
			rc.Billing.BilledMicros = 5_000
			proxy.set(carries("void"), loseAnswer, 1)
			p.ProcessResponse(context.Background(), rc)
			rc.Release()
			if n := proxy.picked(); n != 0 {
				t.Errorf("%d voids sent after hop 2 took its hold", n)
			}
			if a, err := p.orgLedger.Account(context.Background(), testOrg); err != nil || a.HeldMicros != 0 || a.SpentMicros != 5_000 {
				t.Errorf("account %+v, %v; want 5000 spent and nothing held", a, err)
			}
		})
	}
}

// A void whose hold never reached the ledger changes no amount. When the hold
// arrives after its void, it is not taken: nothing would end it.
func TestVoidWithoutAHold(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			ctx := context.Background()
			rig.ledger.SetMicros(testOrg, 100_000)
			if _, err := rig.ledger.Reserve(ctx, testOrg, "other", 10_000, time.Minute, billing.ReserveNew); err != nil {
				t.Fatal(err)
			}
			before, _ := rig.ledger.Account(ctx, testOrg)
			if _, err := rig.ledger.Void(ctx, testOrg, "late", billing.Settlement{OrgID: testOrg, RequestID: "late"}); err != nil {
				t.Fatal(err)
			}
			for _, mode := range []billing.ReserveMode{billing.ReserveNew, billing.ReserveAdd} {
				// Unavailable is the 503. A refused status would be the 402.
				res, err := rig.ledger.Reserve(ctx, testOrg, "late", 20_000, time.Minute, mode)
				if !errors.Is(err, billing.ErrUnavailable) || res.Status != "" {
					t.Errorf("%s after the void: %+v, %v; want unavailable", mode, res, err)
				}
			}
			if after, err := rig.ledger.Account(ctx, testOrg); err != nil || after != before {
				t.Errorf("account %+v, %v; want %+v", after, err, before)
			}
			if out := rig.outbox(t, testOrg); len(out) != 1 || out[0]["kind"] != "void" || out[0]["billed_micros"] != "0" {
				t.Errorf("outbox %v, want one void of 0", out)
			}
		})
	}
}
