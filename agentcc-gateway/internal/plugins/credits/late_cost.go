package credits

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
)

// LateCosts lets a call whose provider tells its cost later wait for that cost.
type LateCosts struct {
	Store  finalcost.Store
	Limits finalcost.Limits
	// Lookups are finalcost.Worker.Lookups. With none, no call waits, and those that
	// do are settled.
	Lookups    []time.Duration
	MaxLookups int
	Cost       func(context.Context, finalcost.Record) (int64, error)
	// Bookers count a call's cost after this plugin. A call that waits is counted there
	// when it is settled.
	Bookers []finalcost.Booker
	// Payer describes rc's request for Log, without a key or a text of the call. Log
	// logs what a call that waited is charged.
	Payer func(rc *models.RequestContext) (json.RawMessage, error)
	Log   func(ctx context.Context, rec finalcost.Record, s billing.Settlement) error
	// Marks keeps what a call that was sent is charged when nothing settles it. nil
	// keeps nothing: such a call is not charged.
	Marks finalcost.Marks
	// Connections is how many connections Marks shares with the ledger.
	Connections int
	// Price prices a request that ends before the cost plugin saw it.
	Price func(rc *models.RequestContext)
	Now   func() time.Time // nil is time.Now
}

// SetLateCosts lets calls wait for their cost. Without it, a call is settled when it
// ends. Call it before the gateway serves.
func (p *Plugin) SetLateCosts(l LateCosts) {
	if l.Now == nil {
		l.Now = time.Now
	}
	p.late, p.markWrites = &l, make(chan struct{}, markPlaces(l.Connections))
	p.lateWorker = &finalcost.Worker{
		Store: l.Store, Marks: l.Marks, Lookups: l.Lookups, MaxLookups: max(l.MaxLookups, 1), Now: l.Now,
		Cost: l.Cost, AtCost: atFinalCost, Keep: p.keepWaiting, Settle: p.settleLate,
	}
}

// LateCostWorker is the worker that settles the calls that wait, nil without
// SetLateCosts.
func (p *Plugin) LateCostWorker() *finalcost.Worker { return p.lateWorker }

// StartLateCosts runs the worker until ctx ends. Drain waits for it.
func (p *Plugin) StartLateCosts(ctx context.Context) {
	if p.lateWorker != nil {
		p.lateRunning.Go(func() { p.lateWorker.Run(ctx) })
	}
}

// stopLateCosts waits until the worker, whose ctx has ended, has stopped, at most
// until ctx ends. Another replica goes on with the calls.
func (p *Plugin) stopLateCosts(ctx context.Context) {
	stopped := make(chan struct{})
	go func() {
		p.lateRunning.Wait()
		close(stopped)
	}()
	select {
	case <-stopped:
	case <-ctx.Done():
	}
}

// firstLookup is the least time from the end of a call to its first lookup.
const firstLookup = 2 * time.Second

// settledLater leaves rc's call to the worker that settled it, when res says that one
// did: it also counts the call and logs its cost.
func settledLater(rc *models.RequestContext, res billing.SettleResult) {
	if res.Late {
		rc.Billing.WaitsForCost = true
	}
}

// waitForCost lets rc's call wait for its cost, when its provider can tell it. It
// reports false when the call is to be settled at once, at what rc's billing says. That
// is what the call costs without a wait, or its fallback (stoppedCharge) when as many
// calls of its organization wait as may.
//
// When the save fails although the call was saved, both the request and a worker
// settle the call. The ledger takes the first one. That is the request, unless Redis
// is slower than firstLookup, and settledLater handles the other case.
func (p *Plugin) waitForCost(rc *models.RequestContext, org string) bool {
	if p.late == nil || len(p.late.Lookups) == 0 {
		return false
	}
	a, lookup, ok := lateCostAttempt(rc)
	if !ok {
		return false
	}
	now := p.late.Now()
	endMark(rc) // a mark that is written after the save would stay
	rec, err := p.waitingRecord(rc, org, a, lookup, now)
	if err == nil {
		err = p.late.Store.Save(context.Background(), rec, now.Add(max(p.late.Lookups[0], firstLookup)), p.late.Limits)
	}
	if errors.Is(err, finalcost.ErrOrgFull) {
		p.chargeInstead(rc, func(_ int, x *models.Attempt) int64 {
			if x.AttemptID != a.AttemptID {
				return 0
			}
			return stoppedCharge(rc, x)
		})
		return false
	}
	if err != nil {
		p.warnNotWaiting(rc, org, err)
		return false
	}
	rc.Billing.WaitsForCost, rc.Billing.Reserved = true, false
	p.keepWaiting(context.Background(), rec)
	return true
}

// warnNotWaiting logs, at most once a minute, that a call could not wait for its cost.
func (p *Plugin) warnNotWaiting(rc *models.RequestContext, org string, why error) {
	now, last := p.late.Now().UnixNano(), p.lateWarned.Load()
	if now-last < int64(time.Minute) || !p.lateWarned.CompareAndSwap(last, now) {
		return
	}
	slog.Warn("managed credits: a call does not wait for its cost and is charged at once", "request_id", rc.RequestID,
		"org_id", org, "charged_micros", rc.Billing.BilledMicros, "error", why)
}

// keepWaiting lets everything that rec holds live until its next lookup, and a hold's
// normal time more. A hold that ends early lets the org spend more; the call is still
// charged.
func (p *Plugin) keepWaiting(ctx context.Context, rec finalcost.Record) {
	now := p.late.Now()
	ttl := finalcost.LatestNext(p.late.Lookups, rec.EndedAt, now).Sub(now) + p.settings.holdTTL()
	if _, err := p.orgLedger.KeepWaiting(ctx, rec.OrgID, rec.HoldID, ttl); err != nil {
		slog.Warn("managed credits: the hold of a call that waits for its cost may end early",
			"request_id", rec.HoldID, "org_id", rec.OrgID, "error", err)
	}
	for _, b := range p.late.Bookers {
		booking, ok := rec.Bookings[b.Name()]
		if !ok {
			continue
		}
		if err := b.Keep(ctx, booking, ttl); err != nil {
			slog.Warn("managed credits: a budget may stop holding a call that waits for its cost",
				"request_id", rec.HoldID, "org_id", rec.OrgID, "budget", b.Name(), "error", err)
		}
	}
}

// withoutCost takes back what rc's call would be charged without a wait. Nothing
// reports it as the cost of the call.
func withoutCost(rc *models.RequestContext) {
	for _, k := range []string{"cost", "cost_base", "cost_markup_percent", "usage_estimated"} {
		delete(rc.Metadata, k)
	}
	rc.Metadata["cost_source"] = string(models.CostSourceUnpriced)
	rc.Billing.CostSource = models.CostSourceUnpriced
	rc.Billing.Charge.Known, rc.Billing.Charge.Billable = false, true
}

// settleLate settles rec at rec.Decided, counts it on the budgets and logs its cost. When
// a worker had settled the call before and stopped, both are done again: a budget counts a
// call once (bookLate), and the request log keeps one entry. A call that its request
// settled is on the budgets and in the log already, and so is one from Marks
// (finalcost.Record.Unsettled) that was settled as a call that waited.
func (p *Plugin) settleLate(ctx context.Context, rec finalcost.Record) error {
	s := *rec.Decided
	s.LateID = rand.Text()
	if rec.Unsettled {
		s.LateID = billing.MarkLateID + s.LateID
	}
	settle := p.orgLedger.Settle
	if s.BilledMicros <= 0 {
		settle = p.orgLedger.Void
	}
	began := p.late.Now().Round(0) // the time of day goes on while a machine stands still
	res, err := settle(ctx, rec.OrgID, rec.HoldID, s)
	if err != nil {
		// Redis may have settled it and answered too late. Only this attempt knows its
		// LateID, so only it can still learn that and count the call on the budgets.
		res, err = settle(ctx, rec.OrgID, rec.HoldID, s)
	}
	if err != nil || !res.Applied && !res.Late {
		return err
	}
	p.bookLate(ctx, rec, s, res, began)
	if p.late.Log != nil {
		if err := p.late.Log(ctx, rec, s); err != nil {
			slog.Error("managed credits: the cost of a call that waited for it is not in the request log",
				"request_id", rec.HoldID, "org_id", rec.OrgID, "micros", s.BilledMicros, "error", err)
		}
	}
	return nil
}

// bookLate counts what the ledger charged for rec, as res says, on the budgets. began is
// when the settlement began. Each budget knows the call by its id and counts it once, but
// only for a time: a call that was charged longer ago than billing.LateBookingWindow may
// be counted already, by a gateway that took it over while this one stood still. What the
// budgets hold for such a call ends by itself.
func (p *Plugin) bookLate(ctx context.Context, rec finalcost.Record, s billing.Settlement, res billing.SettleResult, began time.Time) {
	slog.Info("managed credits: settled a call that waited for its cost", "again", res.Late, "request_id", rec.HoldID, "org_id", rec.OrgID,
		"charged_micros", s.BilledMicros, "without_cost_micros", rec.Fallback.BilledMicros, "cost_source", s.CostSource)
	for _, b := range p.late.Bookers {
		booking, ok := rec.Bookings[b.Name()]
		if !ok {
			continue
		}
		// How long ago it was charged when the ledger answered, and the time since.
		if age := res.LateAge + p.late.Now().Round(0).Sub(began); age > billing.LateBookingWindow {
			if s.BilledMicros <= 0 {
				continue
			}
			slog.Error("managed credits: a budget may not count a call that waited for its cost: it was charged too long ago",
				"request_id", rec.HoldID, "org_id", rec.OrgID, "budget", b.Name(), "micros", s.BilledMicros, "charged_before", age)
			continue
		}
		if err := b.Book(ctx, "late:"+rec.HoldID, res.Late, booking, max(s.BilledMicros, 0)); err != nil {
			slog.Error("managed credits: a budget does not count a call that waited for its cost",
				"request_id", rec.HoldID, "org_id", rec.OrgID, "budget", b.Name(), "micros", s.BilledMicros, "error", err)
		}
	}
}

// lateCostAttempt is rc's attempt whose cost can still be asked for: its last one that
// was sent. ok is false for a request that ends as it is.
func lateCostAttempt(rc *models.RequestContext) (a models.Attempt, lookup models.CostLookup, ok bool) {
	b := &rc.Billing
	if !b.Reserved || b.OwnedRequest || b.InclusiveDispatched || rc.Flags.CacheHit {
		return a, lookup, false
	}
	attempts := slices.DeleteFunc(rc.AttemptsSnapshot(), func(a models.Attempt) bool { return a.NeverSent() })
	if len(attempts) == 0 {
		return a, lookup, false
	}
	a = attempts[len(attempts)-1]
	if a.CredentialType != models.CredentialManaged || a.ProviderRejected || a.Pricing == nil || a.Pricing.HoldMicros <= 0 {
		return a, lookup, false
	}
	lookup, ok = a.LateCost()
	return a, lookup, ok
}

// waitingRecord is rc's call as it waits for the cost of a. It does not change rc.
func (p *Plugin) waitingRecord(rc *models.RequestContext, org string, a models.Attempt, lookup models.CostLookup, endedAt time.Time) (finalcost.Record, error) {
	rec := finalcost.Record{
		OrgID: org, HoldID: rc.RequestID, Fallback: settlementOf(rc, org),
		AttemptID: a.AttemptID, AttemptLandedMicros: a.LandedCostMicros,
		UpstreamFeeBps: a.UpstreamFeeBps, ProcessingFeeBps: a.ProcessingFeeBps,
		Provider: a.Provider, GenerationID: lookup.GenerationID, Credential: lookup.Credential,
		EndedAt: endedAt,
	}
	p.chargeStopped(rc, &a, &rec)
	var err error
	if rec.Bookings, err = p.bookings(rc); err != nil {
		return rec, err
	}
	if p.late.Payer != nil {
		if rec.Payer, err = p.late.Payer(rc); err != nil {
			return rec, fmt.Errorf("payer: %w", err)
		}
	}
	return rec, nil
}

// bookings are what the bookers need to count rc's call later.
func (p *Plugin) bookings(rc *models.RequestContext) (map[string]json.RawMessage, error) {
	all := map[string]json.RawMessage{}
	for _, b := range p.late.Bookers {
		booking, err := b.Booking(rc)
		if err != nil {
			return nil, fmt.Errorf("%s: %w", b.Name(), err)
		}
		if booking != nil {
			all[b.Name()] = booking
		}
	}
	return all, nil
}

// stoppedCharge is what a, a stream that its caller stopped, is charged when its cost
// does not come: its Pricing.StoppedMicros and its fees, within its hold. The text of a
// misses what the provider generated and did not send. 0 when the text is worth as much,
// and for an attempt that is charged at its hold (chargeAtHold).
func stoppedCharge(rc *models.RequestContext, a *models.Attempt) int64 {
	marked := rc.Metadata[metaUsageUnreadable] == UsageDispatchedWithoutUsage
	if !a.CallerStopped || a.Pricing.StoppedMicros == nil || attemptHold(a, true, marked, 0) > 0 {
		return 0
	}
	charge := min(max(a.Pricing.StoppedMicros(rc), a.BilledCostMicros)+a.Pricing.FeeMicros, a.Pricing.HoldMicros)
	if charge == a.BilledCostMicros {
		return 0
	}
	return charge
}

// chargeStopped makes the fallback of rec the stoppedCharge of a, as chargeInstead would
// on rc, which it does not change.
func (p *Plugin) chargeStopped(rc *models.RequestContext, a *models.Attempt, rec *finalcost.Record) {
	charge := stoppedCharge(rc, a)
	if charge <= 0 {
		return
	}
	markupBps := p.settings.markupBps()
	upstream := charge * 10000 / int64(10000+markupBps)
	rec.Fallback, _ = repriced(*rec, charge, upstream, upstream)
	rec.AttemptLandedMicros = upstream
	rec.Fallback.MarkupBps, rec.Fallback.UsageEstimated = markupBps, true
	if !slices.ContainsFunc(rc.AttemptsSnapshot(), func(o models.Attempt) bool {
		return o.AttemptID != a.AttemptID && o.Billable && o.CostSource != models.CostSourceCatalogMax
	}) {
		rec.Fallback.CostSource = string(models.CostSourceCatalogMax)
	}
}

// atFinalCost is rec's settlement when the provider charged upstream micros for the
// attempt that it asks for: that with the markup, and the other attempts as they are.
func atFinalCost(rec finalcost.Record, upstream int64) billing.Settlement {
	billed, landed := cost.BilledAndLanded(upstream, rec.Fallback.MarkupBps, rec.UpstreamFeeBps, rec.ProcessingFeeBps)
	s, others := repriced(rec, billed, upstream, landed)
	s.CostSource = string(models.CostSourceProviderReported)
	s.UsageEstimated = s.UsageEstimated && others // theirs may still be an estimate
	return s
}

// repriced is rec's fallback with these amounts for the attempt that it asks for.
// others is whether another attempt is billed too.
func repriced(rec finalcost.Record, billed, upstream, landed int64) (s billing.Settlement, others bool) {
	s = rec.Fallback
	s.Attempts = slices.Clone(s.Attempts)
	for i := range s.Attempts {
		a := &s.Attempts[i]
		if a.AttemptID != rec.AttemptID {
			others = others || a.BilledMicros > 0
			continue
		}
		s.BilledMicros += billed - a.BilledMicros
		s.UpstreamMicros += upstream - a.UpstreamMicros
		a.BilledMicros, a.UpstreamMicros = billed, upstream
	}
	s.LandedMicros += landed - rec.AttemptLandedMicros
	s.MarkupMicros = s.BilledMicros - s.UpstreamMicros
	return s, others
}
