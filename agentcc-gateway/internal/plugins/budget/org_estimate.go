package budget

import (
	"fmt"
	"math"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// EstimateState is what the gateway knows of a call's cost before it is sent.
type EstimateState int

const (
	// Unpriced: the call has no price, so it is never counted (unpricedCost).
	Unpriced EstimateState = iota
	// Unestimated: the call has a price, but its size is not known yet, as
	// for every call Estimable says no to.
	Unestimated
	// Estimated: USD is the call's worst-case cost, 0 for a free model.
	Estimated
)

// CallEstimate is the cost of a call as known before it is sent.
type CallEstimate struct {
	State EstimateState
	USD   float64
}

// Estimable reports whether a call's worst-case cost can be read from its
// request: a chat body, priced by tokens.
func Estimable(rc *models.RequestContext) bool {
	return rc.Request != nil && isChat(rc)
}

func isChat(rc *models.RequestContext) bool {
	return rc.EndpointType == "" || rc.EndpointType == "chat"
}

// SetAdmissionEstimator installs the estimate of a call's worst-case cost, at
// the same prices and markup as the cost recorded after the call; set it
// before the gateway serves.
func (p *Plugin) SetAdmissionEstimator(f func(rc *models.RequestContext) CallEstimate) {
	p.estimate = f
}

// callEstimate is the estimate of rc's cost. A call the estimator finds no
// price for may still have one in the budget's own table, which calculateCost
// books it at; without an estimator nothing says that a call has no price.
func (p *Plugin) callEstimate(rc *models.RequestContext) CallEstimate {
	e := CallEstimate{State: Unestimated}
	if p.estimate != nil {
		e = p.estimate(rc)
	}
	if e.State == Estimated {
		if !(e.USD >= 0) || math.IsInf(e.USD, 1) {
			return CallEstimate{State: Unestimated}
		}
		return e
	}
	if _, ok := p.pricing.lookupModelPricing(rc.SpendModel()); ok {
		e.State = Unestimated
	}
	return e
}

// requireEstimate refuses, under budgets.admission_estimate, a chat call whose
// cost is not known before it is sent: it cannot be held to the budget.
func requireEstimate(rc *models.RequestContext, e CallEstimate) *models.APIError {
	if !isChat(rc) || e.State == Estimated {
		return nil
	}
	return models.ErrLimit(http.StatusBadRequest, models.ErrTypeInvalidRequest, "budget_unenforceable",
		"This request's cost cannot be estimated, so it cannot be checked against the org budget (budgets.admission_estimate is on).",
		models.PaymentMeta{})
}

// unpricedCost is what a call with no price counts for against a budget, held
// before it is sent and booked after it: nothing, so it always passes a level
// that is not spent yet. It is never a guess: the model may be free to the
// org. provider served the call (a fallback may have changed it); no provider
// is treated differently.
func unpricedCost(_ string) float64 { return 0 }

// worstCaseMessage is the detail of a refusal on the estimate: the call's
// worst-case cost against what is left of the level's limit.
func worstCaseMessage(level, key string, estimate, remaining float64) string {
	if remaining < 0 {
		remaining = 0
	}
	name := "org budget"
	if level != "org" {
		name = fmt.Sprintf("%s '%s' budget", level, key)
	}
	return fmt.Sprintf("%s: this request's worst-case cost $%s exceeds the $%s left", name, usdAmount(estimate), usdAmount(remaining))
}

// ledgerUnreadableRefusal is the 503 of a blocking level whose shared ledger
// cannot be read, under budgets.admission_estimate: the local counter would
// miss other replicas' spend. The message names the level only, never spend.
func ledgerUnreadableRefusal(level, key string) *models.APIError {
	name := "org budget"
	if level != "org" {
		name = fmt.Sprintf("%s '%s' budget", level, key)
	}
	return models.ErrLimit(http.StatusServiceUnavailable, models.ErrTypeServer, "budget_state_unavailable",
		"The "+name+" cannot be checked right now: the spend ledger is unreachable. Retry shortly.",
		models.PaymentMeta{RemedyHint: "retry", Reason: models.ReasonRedisUnavailable, RetryAfterSec: 5})
}
