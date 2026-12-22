package main

import (
	"math"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
	"github.com/futureagi/agentcc-gateway/internal/models"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
)

// orgAdmissionEstimator is what the budget plugin knows of a call's cost
// before it is sent: the same admission.WorstCase the run-budget plugin uses,
// at the price the call is recorded at after it. For a call on the org's own
// provider that is byokPrice, which reads the org's prices too; for a managed
// call it is the gateway's price lookup and its markup. prices and modelMaxOut
// are read per call because the server installs them after the plugin is
// built. A call that is not chat has a price but no estimate.
func orgAdmissionEstimator(
	prices models.PriceLookup,
	byokPrice func(rc *models.RequestContext, providerID, model string) (models.PriceCard, bool),
	modelMaxOut func(providerID, model string) int,
	markupPercent float64, reserveDefaultOutput int,
) func(rc *models.RequestContext) budgetplugin.CallEstimate {
	markup := 0
	if markupPercent > 0 {
		markup = int(math.Round(markupPercent * 100))
	}
	return func(rc *models.RequestContext) budgetplugin.CallEstimate {
		managed := rc.Metadata["billing_mode"] == models.BillingModeManaged
		model := rc.Model
		if rc.Request != nil && rc.Request.Model != "" {
			model = rc.Request.Model
		}
		lookup, bps := prices, markup
		if !managed {
			card, priced := byokPrice(rc, rc.Provider, model)
			if !priced {
				return budgetplugin.CallEstimate{State: budgetplugin.Unpriced}
			}
			lookup, bps = func(string, string, string) (models.PriceCard, bool) { return card, true }, 0
		}
		if !budgetplugin.Estimable(rc) {
			return budgetplugin.CallEstimate{State: budgetplugin.Unestimated}
		}
		maxOut := 0
		if modelMaxOut != nil {
			maxOut = modelMaxOut(rc.Provider, model)
		}
		e := admission.WorstCase(rc, rc.Provider, model, lookup, bps, billing.DefaultMaxOut(maxOut, reserveDefaultOutput))
		switch {
		case e.Priced:
			return budgetplugin.CallEstimate{State: budgetplugin.Estimated, USD: billing.MicrosToUSD(e.Micros)}
		case managed && e.Unpriced:
			return budgetplugin.CallEstimate{State: budgetplugin.Unpriced}
		}
		return budgetplugin.CallEstimate{State: budgetplugin.Unestimated}
	}
}
