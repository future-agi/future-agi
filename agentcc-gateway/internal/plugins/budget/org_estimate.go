package budget

import (
	"fmt"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// SetAdmissionEstimator installs the estimate of a call's worst-case cost in
// USD, at the same prices and markup as the cost recorded after the call (ok
// false: the call cannot be priced). It is read only for an org whose
// budgets.admission_estimate is on; set it before the gateway serves.
func (p *Plugin) SetAdmissionEstimator(f func(rc *models.RequestContext) (usd float64, ok bool)) {
	p.estimate = f
}

// estimateFor is the call's worst-case cost for an org that opted in. A call
// that cannot be priced, or a gateway with no estimator, cannot be held to
// the budget, so it is refused.
func (p *Plugin) estimateFor(rc *models.RequestContext) (float64, *models.APIError) {
	if p.estimate != nil {
		if usd, ok := p.estimate(rc); ok && usd >= 0 {
			return usd, nil
		}
	}
	return 0, models.ErrLimit(http.StatusBadRequest, models.ErrTypeInvalidRequest, "budget_unenforceable",
		"This request's cost cannot be estimated, so it cannot be checked against the org budget (budgets.admission_estimate is on).",
		models.PaymentMeta{})
}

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
