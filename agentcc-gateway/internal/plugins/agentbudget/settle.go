package agentbudget

import (
	"context"
	"log/slog"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// finish settles a held call at what it cost, after the cost plugin priced
// it, or voids its hold when it cost nothing (an error before anything was
// billed, a cache hit). Once per call: the finalizer voids a hold nothing
// finished.
func (p *Plugin) finish(rc *models.RequestContext, st *runState) {
	if st.native {
		p.finishNative(rc, st, false)
		return
	}
	if waits(rc, st) {
		return // Book settles it
	}
	if !st.reserved || !st.done.CompareAndSwap(false, true) {
		return
	}
	cost := callCost(rc)
	if st.strict == nil && cost == 0 && !isManaged(rc) && served(rc) && !orgCustomPriced(rc) && st.estPriced && st.estMicros > 0 {
		// A BYOK call whose upstream cost is unknown counts at its catalog
		// worst case, marked estimated.
		cost = st.estMicros
		rc.Billing.UsageEstimated = true
		rc.Metadata["usage_estimated"] = "true"
	} else if more := answerWithoutCost(rc); st.strict == nil && cost > 0 && !isManaged(rc) && served(rc) && more > 0 {
		// Only the attempts that were lost before it have a cost.
		cost += more
		rc.Billing.UsageEstimated = true
		rc.Metadata["usage_estimated"] = "true"
	}
	ctx := context.Background()
	var res redisstate.AgentBudgetState
	var err error
	if st.strict != nil {
		var known bool
		cost, known = st.strict.ActualSpend(rc)
		if !known {
			defer st.done.Store(false) // a later finish may carry authoritative usage
			rc.Metadata["run_budget_state"] = "uncertain"
			if err := p.deps.Store.FenceStrict(ctx, st.org, st.scope, st.holdID); err != nil {
				slog.Error("strict run uncertainty fence unavailable; reservation retained", "org_id", st.org, "scope", st.scope, "error", err)
			}
			return
		}
		res, err = p.deps.Store.Complete(ctx, st.org, st.scope, st.holdID, cost, st.pol.scopeTTL)
		if err != nil {
			res, err = p.deps.Store.Complete(ctx, st.org, st.scope, st.holdID, cost, st.pol.scopeTTL)
		}
	} else {
		res, err = p.settleHold(ctx, st.org, st.scope, st.holdID, cost, st.pol.scopeTTL)
	}
	if err != nil {
		if st.strict != nil {
			// A refused actual must block new work now, not merely leave a
			// quote-sized hold until expiry. A later valid actual can retry.
			defer st.done.Store(false)
			rc.Metadata["run_budget_state"] = "uncertain"
			if fenceErr := p.deps.Store.FenceStrict(ctx, st.org, st.scope, st.holdID); fenceErr != nil {
				slog.Error("strict run uncertainty fence unavailable; reservation retained", "org_id", st.org, "scope", st.scope, "error", fenceErr)
			}
		}
		slog.Error("run budget settlement unavailable; strict reservations remain held",
			"request_id", rc.RequestID, "org_id", st.org, "scope", st.scope, "cost_micros", cost, "error", err)
		return
	}
	for _, id := range st.moreHolds { // after the cost is counted, so that no other call takes it first
		if after, err := p.runScopes().Void(ctx, st.org, st.scope, id, st.pol.scopeTTL); err == nil {
			res = after
		}
	}
	if res.HasLimit() {
		recordRemaining(rc, res.RemainingMicros())
	}
}

// settleHold counts cost, what a call cost, in the scope and releases its hold.
func (p *Plugin) settleHold(ctx context.Context, org, scope, holdID string, cost int64, ttl time.Duration) (redisstate.AgentBudgetState, error) {
	if cost <= 0 {
		return p.runScopes().Void(ctx, org, scope, holdID, ttl)
	}
	return p.runScopes().Settle(ctx, org, scope, holdID, cost, ttl)
}

// callCost is what the call cost its run, in micros: the sum over its
// billable attempts of the billed amount for a managed attempt and the
// upstream cost for a BYOK one, else, when it recorded no attempt that was
// sent (none at all, or only skipped ones), the request's own billed
// (managed) or upstream (BYOK) cost, which the cost plugin then priced as
// the one attempt the request made. An unanswered attempt on an own key counts
// at the most that it can have cost, when that is more than what was recorded. A
// cache hit costs nothing.
func callCost(rc *models.RequestContext) int64 {
	if rc.Flags.CacheHit {
		return 0
	}
	attempts := rc.AttemptsSnapshot()
	if !anySent(attempts) {
		if isManaged(rc) {
			return max(rc.Billing.BilledMicros, 0)
		}
		return max(rc.Billing.UpstreamMicros, 0)
	}
	sum := ownKeyCost(attempts)
	for i := range attempts {
		if a := &attempts[i]; a.Billable && a.CredentialType == models.CredentialManaged {
			sum += max(a.BilledCostMicros, 0)
		}
	}
	return sum
}

// ownKeyCost is the part of callCost of the attempts on an own key.
func ownKeyCost(attempts []models.Attempt) (sum int64) {
	for i := range attempts {
		a := &attempts[i]
		switch {
		case a.CredentialType == models.CredentialManaged:
		case a.Unanswered:
			sum += max(a.MostMicros(), recordedMicros(a))
		default:
			sum += recordedMicros(a)
		}
	}
	return sum
}

// answerWithoutCost is the most that the attempt that answered can have cost, when it
// ran on an own key and has neither a usage nor a recorded cost; else 0.
func answerWithoutCost(rc *models.RequestContext) int64 {
	attempts := rc.AttemptsSnapshot()
	for i := len(attempts) - 1; i >= 0; i-- {
		a := &attempts[i]
		if a.Outcome != models.OutcomeSuccess {
			continue
		}
		if a.Unanswered || a.CredentialType == models.CredentialManaged || a.PromptTokens+a.CompletionTokens > 0 || a.UpstreamCostMicros > 0 {
			return 0
		}
		return a.MostMicros()
	}
	return 0
}

// recordedMicros is the recorded cost of an attempt on an own key, 0 when it has none.
func recordedMicros(a *models.Attempt) int64 {
	if !a.Billable {
		return 0
	}
	return max(a.UpstreamCostMicros, 0)
}

// anySent reports whether any of attempts was sent: a skipped attempt and one
// of a provider that could not be set up never were, and never carry the
// request's charge.
func anySent(attempts []models.Attempt) bool {
	for i := range attempts {
		if attempts[i].Outcome != models.OutcomeSkipped && !attempts[i].NotSent {
			return true
		}
	}
	return false
}

// served reports whether an upstream answered the call.
func served(rc *models.RequestContext) bool {
	return len(rc.Errors) == 0 && !rc.Flags.ShortCircuited && !rc.Flags.CacheHit
}

// orgCustomPriced reports whether the call's cost was explicitly priced by the
// organization's own custom price so a $0 cost is treated as known free rather
// than unknown.
func orgCustomPriced(rc *models.RequestContext) bool {
	if rc.Billing.CostSource == models.CostSourceOrgCustom {
		return true
	}
	attempts := rc.AttemptsSnapshot()
	if !anySent(attempts) {
		return false
	}
	seenBillable := false
	for i := range attempts {
		a := &attempts[i]
		if !a.Billable {
			continue
		}
		seenBillable = true
		if a.CostSource != models.CostSourceOrgCustom {
			return false
		}
	}
	return seenBillable
}
