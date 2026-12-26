package credits

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	// maxMarkWrites is how many marks are written at the same time, see markPlaces.
	maxMarkWrites = 16
	// markGrace is the time from the last try to settle a call to the charge by its mark.
	markGrace = time.Hour
)

// callMark is the mark of one request (LateCosts.Marks): what the request is charged
// when it was sent and nothing settles it. It is written beside the call, which never
// waits for it, and only the end of the request does.
type callMark struct {
	mu      sync.Mutex
	writes  sync.WaitGroup
	ended   chan struct{} // closed when no write starts any more
	number  int64         // of the last write
	attempt int64         // counts BeforeSend and NotCharged, so that a late send is known as one
	sent    string        // the attempt that was sent and may still be charged without an answer
	charges bool          // the last write charges the call, also one that waits for its place
	stored  bool          // the store may have a mark
}

// markPlaces is how many marks are written at the same time on a store with this many
// connections: a quarter of them, so that a slow store keeps the rest for the holds and
// the settlements.
func markPlaces(connections int) int {
	return min(max(connections/4, 1), maxMarkWrites)
}

// marked is rc's mark, nil when nothing of it is to be marked.
func marked(rc *models.RequestContext) *callMark {
	m, _ := rc.Billing.Mark.(*callMark)
	return m
}

// chargedByMarkAfter is the time from the send of a call to the charge by its mark:
// longer than the call can run and its settlement can be sent again.
func (p *Plugin) chargedByMarkAfter() time.Duration {
	return p.maxCallTime + billing.SettlementRetryMaxAge + markGrace
}

// BeforeSend returns what the gateway calls, from any goroutine, when it has sent rc's
// latest attempt: that marks the call. It is nil for an attempt that is not charged when
// it stays without an answer, or whose request has a durable record of its own.
func (p *Plugin) BeforeSend(rc *models.RequestContext) (sent func()) {
	if p.late == nil || p.late.Marks == nil || !rc.Billing.Reserved {
		return nil
	}
	if rc.Billing.OwnedRequest || rc.Billing.InclusiveDispatched {
		p.NotCharged(rc)
		return nil
	}
	m := marked(rc)
	if m == nil {
		m = &callMark{ended: make(chan struct{})}
		rc.Billing.Mark = m
	}
	latest := latestAttempt(rc)
	if p.withoutAnswer(latest) <= 0 {
		return nil
	}
	mark, err := p.encodeMark(rc, p.markOf(rc, latest.AttemptID), nil)
	if err != nil {
		slog.Error("managed credits: a call cannot be marked", "request_id", rc.RequestID, "error", err)
		return nil
	}
	m.mu.Lock()
	m.attempt++
	attempt := m.attempt
	m.mu.Unlock()
	return func() {
		m.mu.Lock()
		defer m.mu.Unlock()
		if m.hasEnded() || m.attempt != attempt {
			return
		}
		m.attempt++ // an adapter can send twice
		m.sent, m.charges = latest.AttemptID, true
		p.write(m, mark)
	}
}

// NotCharged takes rc's latest attempt out of the mark: it ended, and the provider
// answered or never got it. An earlier attempt without an answer stays in it.
func (p *Plugin) NotCharged(rc *models.RequestContext) {
	m := marked(rc)
	if m == nil {
		return
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	m.attempt++
	if m.hasEnded() || !m.charges {
		return
	}
	m.sent = ""
	s := p.markOf(rc, "")
	if rc.Billing.OwnedRequest || rc.Billing.InclusiveDispatched {
		s = billing.Settlement{OrgID: s.OrgID}
	}
	mark, err := p.encodeMark(rc, s, nil)
	if err != nil {
		return
	}
	m.charges = s.BilledMicros > 0
	p.write(m, mark)
}

// write puts mark beside the call, for a caller that has m.mu. It waits for a place until
// the call ends, which ends the mark.
func (p *Plugin) write(m *callMark, mark finalcost.Mark) {
	m.number++
	mark.Number = m.number
	m.writes.Go(func() {
		select {
		case p.markWrites <- struct{}{}:
		default:
			select {
			case p.markWrites <- struct{}{}:
			case <-m.ended:
				return
			}
		}
		defer func() { <-p.markWrites }()
		p.put(m, mark)
	})
}

func (p *Plugin) put(m *callMark, mark finalcost.Mark) error {
	mark.SentAt = p.late.Now()
	if mark.Due.IsZero() {
		mark.Due = mark.SentAt.Add(p.chargedByMarkAfter())
	}
	err := p.late.Marks.Put(context.Background(), mark)
	if !errors.Is(err, billing.ErrNotSent) {
		m.mu.Lock()
		m.stored = true
		m.mu.Unlock()
	}
	if err != nil {
		p.warnMark(mark, err)
	}
	return err
}

// hasEnded reports whether the call ended, for a caller that has m.mu.
func (m *callMark) hasEnded() bool {
	select {
	case <-m.ended:
		return true
	default:
		return false
	}
}

// endMark waits for the writes of rc's mark, at most as long as one of them may take,
// and lets no other start. It reports whether the store may have a mark, which the
// settlement has to end.
func endMark(rc *models.RequestContext) (stored bool) {
	m := marked(rc)
	if m == nil {
		return false
	}
	m.mu.Lock()
	if !m.hasEnded() {
		close(m.ended)
	}
	m.mu.Unlock()
	m.writes.Wait()
	return m.stored
}

// chargeMarked leaves the charge of rc, which ends without a settlement, to its mark: the
// worker takes it at once, and counts it on the budgets, which had not counted it before
// the credits. It reports false when no attempt is charged, and when no store has the mark.
func (p *Plugin) chargeMarked(rc *models.RequestContext, org string) bool {
	stored := endMark(rc)
	m := marked(rc)
	if m == nil || !m.charges {
		return false
	}
	s := p.markOf(rc, m.sent)
	if p.priceAnswer(rc) {
		if rc.Billing.BilledMicros <= 0 {
			return false
		}
		s = settlementOf(rc, org)
	}
	bookings, err := p.bookings(rc)
	if err != nil {
		slog.Error("managed credits: the budgets do not count a call that ended without a settlement", "request_id", rc.RequestID, "org_id", org, "error", err)
	}
	mark, err := p.encodeMark(rc, s, bookings)
	if err == nil {
		m.number++
		mark.Number, mark.Due = m.number, p.late.Now()
		err = p.put(m, mark)
	}
	if err != nil && !stored {
		return false
	}
	slog.Warn("managed credits: a call that was sent ended without a settlement; it is charged later",
		"request_id", rc.RequestID, "org_id", org, "error", err)
	rc.Billing.Reserved, rc.Billing.WaitsForCost = false, true
	rc.Billing.Charge = models.ChargeEvidence{}
	return true
}

// priceAnswer prices rc, which ends without the cost plugin, when its provider told the
// usage. It reports whether rc's billing now has a price.
func (p *Plugin) priceAnswer(rc *models.RequestContext) (priced bool) {
	defer func() {
		if r := recover(); r != nil { // rc can be what the request panicked on
			slog.Error("managed credits: a call that ended without a settlement cannot be priced", "request_id", rc.RequestID, "panic", r)
			priced = false
		}
	}()
	if !rc.Billing.Charge.Finalized {
		if p.late.Price == nil || !reportedUsage(latestAttempt(rc).Usage) {
			return false
		}
		p.late.Price(rc)
	}
	p.chargeAtHold(rc)
	return true
}

func latestAttempt(rc *models.RequestContext) *models.Attempt {
	if attempts := rc.AttemptsSnapshot(); len(attempts) > 0 {
		return &attempts[len(attempts)-1]
	}
	return &models.Attempt{}
}

// withoutAnswer is what a is charged when it stays without an answer (attemptHold).
func (p *Plugin) withoutAnswer(a *models.Attempt) int64 {
	b := *a
	b.DispatchedWithoutUsage, b.Usage = true, nil
	return attemptHold(&b, false, false, 0)
}

// markOf is what rc is charged when the attempt sending stays without an answer: that and
// its earlier attempts without one, within its hold. It does not change rc.
func (p *Plugin) markOf(rc *models.RequestContext, sending string) billing.Settlement {
	s, attempts, left := settlementOf(rc, orgIDOf(rc)), rc.AttemptsSnapshot(), rc.Billing.HoldMicros
	s.MarkupBps = p.settings.markupBps()
	s.BilledMicros, s.UpstreamMicros = 0, 0
	for i := range attempts {
		charge := attemptHold(&attempts[i], false, false, 0)
		if attempts[i].AttemptID == sending {
			charge = p.withoutAnswer(&attempts[i])
		}
		charge = min(charge, left)
		left -= charge
		upstream := charge * 10000 / int64(10000+s.MarkupBps)
		s.Attempts[i].BilledMicros, s.Attempts[i].UpstreamMicros = charge, upstream
		s.BilledMicros += charge
		s.UpstreamMicros += upstream
	}
	s.LandedMicros, s.MarkupMicros = s.UpstreamMicros, s.BilledMicros-s.UpstreamMicros
	s.UsageEstimated, s.CostSource = true, string(models.CostSourceCatalogMax)
	return s
}

// encodeMark is rc's mark at s. It is encoded here because rc changes while the mark is
// written. bookings is nil for a mark that is due when the budgets have long let go of
// the call.
func (p *Plugin) encodeMark(rc *models.RequestContext, s billing.Settlement, bookings map[string]json.RawMessage) (finalcost.Mark, error) {
	rec := finalcost.Record{Version: finalcost.RecordVersion, OrgID: s.OrgID, HoldID: rc.RequestID, Fallback: s, EndedAt: p.late.Now(), Bookings: bookings}
	var err error
	if p.late.Payer != nil {
		if rec.Payer, err = p.late.Payer(rc); err != nil {
			return finalcost.Mark{}, err
		}
	}
	raw, err := json.Marshal(rec)
	return finalcost.Mark{OrgID: rec.OrgID, HoldID: rec.HoldID, Record: raw}, err
}

// warnMark logs, at most once a minute, that the store did not take mark.
func (p *Plugin) warnMark(mark finalcost.Mark, err error) {
	now, last := p.late.Now().UnixNano(), p.markWarned.Load()
	if now-last < int64(time.Minute) || !p.markWarned.CompareAndSwap(last, now) {
		return
	}
	slog.Warn("managed credits: the mark of a call that was sent is not written; the call goes on",
		"request_id", mark.HoldID, "org_id", mark.OrgID, "error", err)
}
