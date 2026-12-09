package main

import (
	"math"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// orgAdmissionEstimator is the worst-case cost in USD that the budget plugin
// holds an opted-in org's call to (budgets.admission_estimate): the same
// admission.WorstCase the run-budget plugin uses, at the gateway's price
// lookup and, for a managed call, its markup, so the estimate is priced as the
// cost recorded after the call. prices and modelMaxOut are read per call
// because the server installs them after the plugin is built. A call with no
// chat request body (not priced by tokens) estimates 0; one the lookup cannot
// price is not ok.
func orgAdmissionEstimator(prices models.PriceLookup, modelMaxOut func(providerID, model string) int, markupPercent float64, reserveDefaultOutput int) func(rc *models.RequestContext) (float64, bool) {
	markup := 0
	if markupPercent > 0 {
		markup = int(math.Round(markupPercent * 100))
	}
	return func(rc *models.RequestContext) (float64, bool) {
		if rc.Request == nil || (rc.EndpointType != "" && rc.EndpointType != "chat") {
			return 0, true
		}
		model := rc.Request.Model
		if model == "" {
			model = rc.Model
		}
		bps := 0
		if rc.Metadata["billing_mode"] == models.BillingModeManaged {
			bps = markup
		}
		maxOut := 0
		if modelMaxOut != nil {
			maxOut = modelMaxOut(rc.Provider, model)
		}
		e := admission.WorstCase(rc, rc.Provider, model, prices, bps, billing.DefaultMaxOut(maxOut, reserveDefaultOutput))
		if e.Unpriced || !e.Priced {
			return 0, false
		}
		return billing.MicrosToUSD(e.Micros), true
	}
}
