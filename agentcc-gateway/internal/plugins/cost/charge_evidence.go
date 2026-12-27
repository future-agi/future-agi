package cost

import "github.com/futureagi/agentcc-gateway/internal/models"

// finalizeChargeEvidence is a display-only projection of the same finalized
// attempts the ledger uses. It neither prices again nor changes settlement.
func finalizeChargeEvidence(rc *models.RequestContext, attempts []models.Attempt, costs []attemptCost) {
	evidence := models.ChargeEvidence{Finalized: true, Known: true}
	for i, c := range costs {
		a := attempts[i]
		unknown := a.InFlight || (!c.priced && (a.Outcome == models.OutcomeCancelled || a.Outcome == models.OutcomeTimeout))
		if !c.billable {
			// The ledger bills this attempt nothing; that alone does not prove
			// its provider charged nothing. Only a non-serving attempt is left
			// unbilled without a price (priceAttempt), so its own usage is all
			// the evidence there is.
			unknown = unknown || (!c.priced && !provenNoCharge(&a, attemptUsage(rc, &a, false)))
		} else {
			// An empty source on a billable serving attempt is the existing measured
			// zero-usage case. Unpriced charges always retain their canonical source.
			unknown = unknown || (!c.priced && c.source != "")
		}
		if unknown != a.ChargeUnknown {
			rc.UpdateAttempt(a.AttemptID, func(x *models.Attempt) { x.ChargeUnknown = unknown })
		}
		evidence.Known = evidence.Known && !unknown
		if !c.billable {
			continue
		}
		evidence.Billable = true
		if c.managed {
			evidence.Micros += c.billed
		} else {
			evidence.Micros += c.upstream
		}
	}
	rc.Billing.Charge = evidence
}

// provenNoCharge reports whether an unbilled attempt is a known zero: it was
// never dispatched, its provider definitively rejected it with no billing
// evidence, or its provider explicitly measured zero tokens. A dispatched
// attempt whose answer carried no usage and no cost, such as a 200 whose
// body could not be read, is unknown, not free.
func provenNoCharge(a *models.Attempt, usage *models.Usage) bool {
	if a.NeverSent() {
		return true
	}
	if a.ProviderRejected && !a.DispatchedWithoutUsage && a.Outcome == models.OutcomeError && !ownedBillingEvidence(a, usage) {
		return true
	}
	return usage.HasPromptTokens() && usage.HasCompletionTokens() && usage.PromptTokens+usage.CompletionTokens == 0
}
