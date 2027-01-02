package credits

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"math/rand/v2"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
	"github.com/futureagi/agentcc-gateway/internal/billing/inclusive"
	"github.com/futureagi/agentcc-gateway/internal/models"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
)

// metaBillingAlert identifies a managed request refused for missing or
// unsupported pricing, without a hold or upstream dispatch.
const metaBillingAlert = "billing_alert"

// A call that ended is settled a few milliseconds after its caller knows: after a
// cancel, or the error event of a stream. The caller's next call must not be refused
// for it, so a call waits this long for the place of another uncovered one.
const placeWait = 500 * time.Millisecond

var placeSteps = []time.Duration{5 * time.Millisecond, 10 * time.Millisecond, 25 * time.Millisecond,
	60 * time.Millisecond, 150 * time.Millisecond, 250 * time.Millisecond}

// tryAgain calls try until it returns false, with a pause of about each of steps
// between two calls. None starts after end, or when ctx has ended.
func tryAgain(ctx context.Context, end time.Time, steps []time.Duration, try func() bool) {
	for _, step := range steps {
		if !try() {
			return
		}
		pause := step - rand.N(step/5) // calls that wait together do not come back together
		if time.Until(end) < pause {
			return
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(pause):
		}
	}
	try()
}

// reserve holds a managed request at its worst-case cost (RESERVE mode new,
// keyed by the request id) and registers the finalizer that voids the hold
// if nothing settles it. It returns the refusal to send instead, or nil.
//
// A call beside another uncovered one tries again for placeWait. It holds no credit
// meanwhile; what other plugins hold for it stays. Each try chooses the output limit
// again, so a call that then runs is the same as without the other one.
func (p *Plugin) reserve(ctx context.Context, rc *models.RequestContext) *models.APIError {
	if rc.Flags.AdmissionDryRun != nil {
		return nil
	}
	if !p.requireOrgCredits {
		return nil
	}
	est := p.primaryEstimate(rc)
	if !est.Priced {
		return models.ErrForbidden("model pricing is not available for Future AGI credits")
	}
	var refused *models.APIError
	var err error
	tryAgain(ctx, time.Now().Add(placeWait), placeSteps, func() bool {
		refused, err = p.holdOutput(rc, rc.Provider, modelOf(rc), est, billing.ReserveNew)
		return err == nil && rc.Billing.BesideUncovered
	})
	if err != nil {
		return ErrBillingUnavailable()
	}
	return refused
}

// ReserveAdd takes a managed fallback hop's own hold (RESERVE mode add, on
// the request's hold) at the hop model's worst-case cost, and reports whether
// the hop may run (BillingHooks). A hop billed to the caller's own
// credentials holds nothing. A refused hold is never retried: the hop is
// skipped (the hop-skipped sentinel).
func (p *Plugin) ReserveAdd(rc *models.RequestContext, providerID, model string) (bool, error) {
	if rc.Flags.AdmissionDryRun != nil {
		return true, nil
	}
	// startAttempt ends the pending state of every hop that is sent, so this one was not:
	// a circuit or a rate limit refused it after its hold.
	p.ReleaseLastAdd(rc)
	clearOutputLimit(rc) // also for a hop on the org's own key, which holds nothing
	if err := p.SealOwned(rc); err != nil {
		return false, err
	}
	// Sealing prices unknown owned outcomes too; a full record of liabilities
	// must not acquire a fallback hold it cannot record or dispatch.
	if rc.Billing.OwnedRequest && !rc.CanRecordAttempt() {
		return false, nil
	}
	if !p.enabled || p.orgLedger == nil || !p.requireOrgCredits || !isManaged(rc) {
		return true, nil
	}
	// Routing replaces the admitted card and endpoint set for each hop.
	est := p.admittedEstimate(rc, providerID, model)
	if !est.Priced {
		return false, nil
	}
	// First, or the give-back would undo it and the next hop would use the hold of an
	// attempt that reported usage.
	keepBilledHold(rc)
	prevHold := rc.Billing.HoldMicros
	prevExcess := rc.Billing.HoldExcessMicros
	prevAttemptHold := rc.Billing.AttemptHoldMicros
	prevUnanswered := rc.Billing.UnansweredMicros
	refused, err := p.holdOutput(rc, providerID, model, est, billing.ReserveAdd)
	if err != nil {
		return false, err
	}
	if refused == nil && !rc.Billing.OwnedRequest {
		rc.Billing.LastAddPending = true
		rc.Billing.LastAddMicros = rc.Billing.HoldMicros - prevHold
		rc.Billing.LastAddPrevExcessMicros = prevExcess
		rc.Billing.LastAddPrevAttemptHold = prevAttemptHold
		rc.Billing.LastAddPrevUnanswered = prevUnanswered
	}
	return refused == nil, nil
}

// ReleaseLastAdd gives back the hold taken by the most recent ReserveAdd when
// that fallback hop is skipped before dispatch: by startAttempt, or before it.
func (p *Plugin) ReleaseLastAdd(rc *models.RequestContext) {
	if rc == nil || rc.Flags.AdmissionDryRun != nil || !rc.Billing.LastAddPending {
		return
	}
	rc.Billing.LastAddPending = false
	give := rc.Billing.LastAddMicros
	rc.Billing.LastAddMicros = 0
	if rc.Billing.OwnedRequest || !rc.Billing.Reserved || p.orgLedger == nil {
		return
	}
	if give > 0 {
		acct, err := p.orgLedger.ReleaseAdd(context.Background(), orgIDOf(rc), rc.RequestID, give)
		if err != nil {
			slog.Warn("managed credits: could not release skipped fallback hold", "request_id", rc.RequestID, "org_id", orgIDOf(rc), "micros", give, "error", err)
			return
		}
		rc.Billing.HoldMicros = max(rc.Billing.HoldMicros-give, 0)
		available := acct.AvailableMicros()
		rc.Billing.CreditsRemainingMicros = &available
	}
	rc.Billing.HoldExcessMicros = rc.Billing.LastAddPrevExcessMicros
	rc.Billing.AttemptHoldMicros = rc.Billing.LastAddPrevAttemptHold
	rc.Billing.UnansweredMicros = rc.Billing.LastAddPrevUnanswered
}

// Void releases the request's unsettled hold (BillingHooks).
func (p *Plugin) Void(rc *models.RequestContext, reason string) {
	if rc.Flags.AdmissionDryRun != nil {
		return
	}
	if p.orgLedger != nil && rc.Billing.Reserved {
		p.void(rc, orgIDOf(rc), reason)
	}
}

// hold runs RESERVE for est on rc's hold. On ok it records the hold on
// rc.Billing and, for the request's first hold, registers the finalizer, and
// returns nil, nil. A hold that does not fit returns its 402; a missing
// account returns the 503 account_state_missing and asks the drain to
// re-push the account. err is the store's failure: managed billing fails
// closed on it.
//
// most is the most that the call can cost. The refusal of an uncovered hold beside
// another one names it: with that much free, the call need not wait.
//
// An ended attempt needs no more than its estimate, unless it reported usage
// (keepBilledHold). So an attempt's hold first uses what the earlier ones hold
// above theirs (HoldExcessMicros). An owned hold does not: its ledger settles each
// attempt at its own hold.
func (p *Plugin) hold(rc *models.RequestContext, model string, est admission.Estimate, most int64, mode billing.ReserveMode) (refused *models.APIError, err error) {
	if rc.Flags.AdmissionDryRun != nil {
		return nil, nil
	}
	rc.Billing.BesideUncovered = false
	org, micros := orgIDOf(rc), est.Micros
	if !rc.Billing.Reserved {
		rc.Billing.HoldExcessMicros, rc.Billing.AttemptExcessMicros = 0, 0
	}
	// A changed price-card/source cannot bypass a previously quarantined listing.
	// This check is also used for ordinary token-priced reservations. Inclusive
	// reservations additionally confirm their provisional hold at the global fence.
	if gate, ok := p.orgLedger.Ledger().(interface {
		InclusiveQuarantined(context.Context, string, string) (bool, error)
	}); ok {
		blocked, e := gate.InclusiveQuarantined(context.Background(), org, model)
		if e != nil {
			return nil, e
		}
		if blocked {
			return nil, billing.ErrOwnership
		}
	}
	var res billing.ReserveResult
	if card := rc.Billing.ReservePrice; rc.Billing.OwnedRequired || rc.Billing.OwnedRequest || (card != nil && card.Inclusive != nil) {
		owner, ok := p.orgLedger.Ledger().(inclusive.OwnedLedger)
		if !ok {
			return nil, billing.ErrUnavailable
		}
		tokenPriced := card == nil || card.Inclusive == nil
		// Allocate before the durable reserve. Failed/undispatched reservations
		// consume a sequence too: their identity must never be reused by a hop.
		attemptID := rc.NewFinancialAttemptID()
		rc.Billing.OwnedAttemptID = ""
		if mixed, ok := owner.(interface {
			ReserveOwned(context.Context, string, string, string, string, int64, time.Duration, billing.ReserveMode, bool, billing.Settlement) (billing.ReserveResult, error)
		}); ok {
			res, err = mixed.ReserveOwned(context.Background(), org, rc.RequestID, attemptID, model, micros, p.settings.holdTTL(), mode, tokenPriced, p.journalOf(rc))
		} else if !tokenPriced && rc.AttemptCount() == 0 {
			res, err = owner.ReserveInclusive(context.Background(), org, rc.RequestID, attemptID, model, micros, p.settings.holdTTL(), mode)
		} else {
			return nil, billing.ErrOwnership
		}
		if err == nil && res.Status == billing.ReserveOK {
			rc.Billing.OwnedRequest = true
			rc.Billing.OwnedAttemptID = attemptID
		}
	} else {
		micros = max(micros-rc.Billing.HoldExcessMicros, 0)
		res, err = p.orgLedger.Reserve(context.Background(), org, rc.RequestID, micros, p.settings.holdTTL(), mode)
	}
	if err != nil {
		slog.Error("managed credits: reserve failed; refusing the managed request", "request_id", rc.RequestID, "org_id", org, "error", err)
		if errors.Is(err, billing.ErrUnavailable) && !errors.Is(err, billing.ErrNotSent) {
			p.unconfirmed(rc, org)
		}
		return nil, err
	}
	switch res.Status {
	case billing.ReserveOK:
		p.held(rc, org, est, micros, res.Account)
		return nil, nil
	case billing.ReserveNoAccount:
		if err := p.orgLedger.MarkNeedsPush(context.Background(), org); err != nil {
			slog.Error("managed credits: could not ask for the account's re-push", "org_id", org, "error", err)
		}
		return errAccountMissing(p.settings.retryAfterSec()), nil
	case billing.ReserveOneAtATime:
		rc.Billing.BesideUncovered = true
		return refusal(billing.ReserveInFlight, most, res.Account, p.settings.GrantOnlyCredits), nil
	default:
		return refusal(res.Status, est.Micros, res.Account, p.settings.GrantOnlyCredits), nil
	}
}

// held records est's hold on rc, for which the ledger added micros. The
// request's first hold registers the finalizer that voids it on any exit path
// nothing settled it on.
func (p *Plugin) held(rc *models.RequestContext, org string, est admission.Estimate, micros int64, acct billing.Account) {
	first := !rc.Billing.Reserved
	rc.Billing.Reserved, rc.Billing.HoldUnconfirmed = true, false
	rc.Billing.HoldMicros += micros
	rc.Billing.HoldExcessMicros += micros - est.Micros
	rc.Billing.AttemptHoldMicros, rc.Billing.UnansweredMicros = est.Micros, est.UnansweredMicros
	available := acct.AvailableMicros()
	rc.Billing.CreditsRemainingMicros = &available
	if first {
		rc.AddFinalizer(func() { p.voidOnExit(rc, org) })
	}
}

// unconfirmed voids, when the request ends, a hold that the ledger may have
// taken without the gateway hearing of it. Not at once: a void closes the
// request's id, and a fallback hop may still hold on it. Such a hop's hold ends
// both. Reserved stays false: nothing here says that the org pays for the call.
func (p *Plugin) unconfirmed(rc *models.RequestContext, org string) {
	if rc.Billing.Reserved || rc.Billing.HoldUnconfirmed || p.orgLedger.Ledger() == nil {
		return
	}
	rc.Billing.HoldUnconfirmed = true
	rc.AddFinalizer(func() {
		if rc.Billing.HoldUnconfirmed {
			p.void(rc, org, "hold_unconfirmed")
		}
	})
}

// primaryEstimate is the request's hold: the highest card in its endpoint
// set when routing filled one (stored as rc.Billing.ReservePrice), else its
// model's card on its provider.
func (p *Plugin) primaryEstimate(rc *models.RequestContext) admission.Estimate {
	return p.admittedEstimate(rc, rc.Provider, modelOf(rc))
}

func (p *Plugin) admittedEstimate(rc *models.RequestContext, providerID, model string) admission.Estimate {
	return p.estimateAt(rc, providerID, model, p.prices)
}

// estimateAt is admittedEstimate at prices.
func (p *Plugin) estimateAt(rc *models.RequestContext, providerID, model string, prices models.PriceLookup) admission.Estimate {
	if capbudget.NativeCapsRequired(rc) {
		if providerID != rc.Provider || model != rc.Model || rc.AttemptCount() != 0 {
			return admission.Estimate{}
		}
		q, ok := capbudget.NativeQuoteFor(rc)
		if !ok {
			return admission.Estimate{}
		}
		// The sealed native quote already pins the exact price snapshot and
		// managed bound. Never reprice nil chat or take another money path.
		micros, priced := q.ManagedHoldMicros()
		return admission.Estimate{Micros: micros, Priced: priced}
	}
	// Capture caller extensions before the first upstream rewrite. Later copies
	// retain them, even if a token hop stripped/overwrote them. Only the gateway's
	// subsequent routing injections disappear; caller extensions still refuse.
	if !rc.Billing.AdmissionCaptured && rc.Request != nil {
		rc.Billing.AdmissionCaptured = true
		rc.Billing.AdmissionExtra = map[string]json.RawMessage{}
		for k, v := range rc.Request.Extra {
			rc.Billing.AdmissionExtra[k] = append(json.RawMessage(nil), v...)
		}
	}
	est := admission.WorstCase(rc, providerID, model, prices, p.settings.markupBps(), p.defaultMaxOut(rc, providerID, model))
	rc.Billing.StoppedMicros, rc.Billing.FeeMicros = p.stoppedMicros(rc, providerID, model, prices, est), 0
	rc.Billing.InclusiveHoldMicros = 0
	if est.Inclusive {
		rc.Billing.InclusiveHoldMicros = est.Micros
	}
	if est.Card != nil {
		rc.Billing.ReservePrice = est.Card
	}
	if est.Unpriced {
		rc.Metadata[metaBillingAlert] = "unpriced"
	}
	return est
}

// stoppedMicros is BillingState.StoppedMicros for a hop with estimate est: a call
// without an answer, for at most managed.reserve_default_output_tokens of output. A
// caller's own limit can be far above what a stopped stream produced.
func (p *Plugin) stoppedMicros(rc *models.RequestContext, providerID, model string, prices models.PriceLookup, est admission.Estimate) func(*models.RequestContext) int64 {
	if !rc.IsStream || rc.Request == nil || !est.Priced || est.Inclusive {
		return nil
	}
	return func(rc *models.RequestContext) int64 {
		most := p.settings.ReserveDefaultOutputTokens
		if most > 0 && rc.Request != nil && billing.OutputCap(rc.Request, p.defaultMaxOut(rc, providerID, model)) > most {
			req := *rc.Request
			req.MaxTokens, req.MaxCompletionTokens = &most, nil
			if lower := admission.WorstCaseOf(rc, &req, providerID, model, prices, p.settings.markupBps(), most); lower.Priced {
				est = lower
			}
		}
		if est.UnansweredMicros != nil {
			return *est.UnansweredMicros
		}
		return est.Micros
	}
}

// defaultMaxOut is the least output a request with no max_tokens is held for:
// min(the model's max output, the org's default_max_tokens_estimate or
// managed.reserve_default_output_tokens). holdOutput holds for more when the
// balance allows it.
func (p *Plugin) defaultMaxOut(rc *models.RequestContext, providerID, model string) int {
	configured := p.settings.ReserveDefaultOutputTokens
	if n := p.orgEstimate(rc); n > 0 {
		configured = n
	}
	modelMax := 0
	if p.maxOutput != nil {
		modelMax = p.maxOutput(providerID, model)
	}
	return billing.DefaultMaxOut(modelMax, configured)
}

// modelOf is the model the request is sent upstream as.
func modelOf(rc *models.RequestContext) string {
	if rc.Request != nil && rc.Request.Model != "" {
		return rc.Request.Model
	}
	if rc.DecisionRequest != nil && rc.DecisionRequest.UpstreamModel != "" {
		return rc.DecisionRequest.UpstreamModel
	}
	if rc.EmbeddingRequest != nil && rc.EmbeddingRequest.Model != "" {
		return rc.EmbeddingRequest.Model
	}
	if rc.ImageRequest != nil && rc.ImageRequest.Model != "" {
		return rc.ImageRequest.Model
	}
	if rc.SpeechRequest != nil && rc.SpeechRequest.Model != "" {
		return rc.SpeechRequest.Model
	}
	if rc.TranscriptionReq != nil && rc.TranscriptionReq.Model != "" {
		return rc.TranscriptionReq.Model
	}
	if rc.TranslationReq != nil && rc.TranslationReq.Model != "" {
		return rc.TranslationReq.Model
	}
	if rc.RerankRequest != nil && rc.RerankRequest.Model != "" {
		return rc.RerankRequest.Model
	}
	if m := rc.Metadata["managed_model"]; m != "" {
		return m
	}
	if rc.RoutedModel != "" {
		return rc.RoutedModel
	}
	return rc.Model
}
