package budget

import (
	"context"
	"fmt"
	"math"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// EstimateState is what the gateway knows of a call's cost before it is sent.
type EstimateState int

const (
	// Unpriced: the call has no price. A blocking level holds and counts it at
	// unpricedHold, any other at nothing.
	Unpriced EstimateState = iota
	// Unestimated: the call has a price, but the request does not tell its
	// cost: audio, pages, a body the gateway cannot read, a vendor's own price.
	Unestimated
	// Estimated: USD is the call's worst-case cost, 0 for a free model.
	Estimated
)

// CallEstimate is the cost of a call as known before it is sent.
type CallEstimate struct {
	State EstimateState
	USD   float64
	// Model is the one the estimate is for: Attempt.Model, or the one the
	// request names.
	Model string
	// LongPrompt reports that a price for long prompts raises USD.
	LongPrompt bool
}

// strict reports whether the call is held to budgets.admission_estimate (admit):
// it needs an estimate, and only a call for text is refused without one
// (requireEstimate).
func (e CallEstimate) strict(admit bool) bool { return admit && e.State == Estimated }

// Attempt is the call to estimate. Provider and Model are what it is sent to;
// an empty Model is the one the request names.
type Attempt struct {
	// DenseText counts the prompt by tokenizer.EstimateDenseTokens, for
	// budgets.admission_estimate. Other budgets count about four characters to a
	// token whatever the text is.
	DenseText       bool
	Kind            models.AttemptKind
	Provider, Model string
	// FullOutput counts the output up to the request's own limit, or up to the
	// model's when it names none; without it an estimate counts no more than a
	// request with no limit is held for.
	FullOutput bool
	// NamedOutput counts the whole limit that the request names, and one that names
	// none as without it.
	NamedOutput bool
}

// Estimator is what the gateway knows of the cost of rc's attempt before it is
// sent.
type Estimator func(ctx context.Context, rc *models.RequestContext, a Attempt) CallEstimate

func isChat(rc *models.RequestContext) bool {
	return rc.EndpointType == "" || rc.EndpointType == "chat"
}

// Generates reports whether rc's endpoint answers with text a model writes, in
// any of the formats the gateway serves: a call priced by its tokens, whose
// output the request can limit.
func Generates(rc *models.RequestContext) bool {
	switch rc.EndpointType {
	case "completion", "anthropic_messages", "responses", "genai_generate", "genai_stream":
		return true
	}
	return isChat(rc)
}

// SetAdmissionEstimator installs the estimate of a call's worst-case cost, at
// the same prices and markup as the cost recorded after the call; set it
// before the gateway serves.
func (p *Plugin) SetAdmissionEstimator(f Estimator) {
	p.estimate = f
}

// callEstimate is the estimate of rc's cost. A call the estimator finds no
// price for may still have one in the budget's own table, which calculateCost
// books it at; without an estimator nothing says that a call has no price.
func (p *Plugin) callEstimate(ctx context.Context, rc *models.RequestContext, a Attempt) CallEstimate {
	e := CallEstimate{State: Unestimated}
	if p.estimate != nil {
		e = p.estimate(ctx, rc, a)
	}
	if e.State == Estimated {
		if !(e.USD >= 0) || math.IsInf(e.USD, 1) {
			return CallEstimate{State: Unestimated, Model: e.Model}
		}
		return e
	}
	if _, ok := p.pricing.lookupModelPricing(rc.SpendModel()); ok {
		e.State = Unestimated
	}
	return e
}

// requireEstimate refuses, under budgets.admission_estimate, a call for text
// (Generates) whose cost is not known before it is sent: it cannot be held to the budget.
func requireEstimate(rc *models.RequestContext, e CallEstimate) *models.APIError {
	if !Generates(rc) || e.State == Estimated {
		return nil
	}
	return models.ErrLimit(http.StatusBadRequest, models.ErrTypeInvalidRequest, "budget_unenforceable",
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
	return name + ": this request's worst-case cost " + exceedsLeft(estimate, remaining)
}

// exceedsLeft compares an estimate with what is left, to the micro-dollar when
// two decimals show the same amount.
func exceedsLeft(estimate, left float64) string {
	cost, rest := usdAmount(estimate), usdAmount(left)
	if cost == rest {
		cost, rest = fmt.Sprintf("%.6f", estimate), fmt.Sprintf("%.6f", left)
	}
	return "$" + cost + " exceeds the $" + rest + " left"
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
