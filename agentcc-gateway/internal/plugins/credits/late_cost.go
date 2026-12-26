package credits

import (
	"encoding/json"
	"fmt"
	"slices"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
)

// SetBookers sets the plugins that count a call's cost after this one. A call that
// waits for its cost is counted there when it is settled. Set them before the gateway
// serves.
func (p *Plugin) SetBookers(bookers ...finalcost.Booker) { p.bookers = bookers }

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

// waitingRecord is rc's call as it waits for the cost of a. rc's billing is already
// what the call is charged when no cost comes (chargeAtHold).
func (p *Plugin) waitingRecord(rc *models.RequestContext, org string, a models.Attempt, lookup models.CostLookup, endedAt time.Time) (finalcost.Record, error) {
	rec := finalcost.Record{
		OrgID: org, HoldID: rc.RequestID, Fallback: settlementOf(rc, org),
		AttemptID: a.AttemptID, AttemptLandedMicros: a.LandedCostMicros,
		UpstreamFeeBps: a.UpstreamFeeBps, ProcessingFeeBps: a.ProcessingFeeBps,
		Provider: a.Provider, GenerationID: lookup.GenerationID, Credential: lookup.Credential,
		EndedAt: endedAt, Bookings: map[string]json.RawMessage{},
	}
	for _, b := range p.bookers {
		booking, err := b.Booking(rc)
		if err != nil {
			return rec, fmt.Errorf("%s: %w", b.Name(), err)
		}
		if booking != nil {
			rec.Bookings[b.Name()] = booking
		}
	}
	return rec, nil
}

// atFinalCost is rec's settlement when the provider charged upstream micros for the
// attempt that it asks for: that with the markup, and the other attempts as they are.
func atFinalCost(rec finalcost.Record, upstream int64) billing.Settlement {
	s := rec.Fallback
	s.Attempts = slices.Clone(s.Attempts)
	billed, landed := cost.BilledAndLanded(upstream, s.MarkupBps, rec.UpstreamFeeBps, rec.ProcessingFeeBps)
	others := false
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
	s.CostSource = string(models.CostSourceProviderReported)
	s.UsageEstimated = s.UsageEstimated && others // theirs may still be an estimate
	return s
}
