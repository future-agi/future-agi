package main

import (
	"math"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
	"github.com/futureagi/agentcc-gateway/internal/modeldb/orgdb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// orgAdmissionEstimator is the worst-case cost in USD that the budget plugin
// holds an opted-in org's call to (budgets.admission_estimate): the same
// admission.WorstCase the run-budget plugin uses, at the org's own price
// (cost_tracking.custom_pricing or model_database.overrides for BYOK calls) or
// the gateway's price lookup and, for a managed call, its markup, so the
// estimate is priced as the cost recorded after the call. prices and
// modelMaxOut are read per call because the server installs them after the
// plugin is built. A call with no chat request body (not priced by tokens)
// estimates 0; one the lookup cannot price is not ok.
func orgAdmissionEstimator(
	prices models.PriceLookup,
	modelMaxOut func(providerID, model string) int,
	orgLookup func(orgID string) *tenant.OrgConfig,
	markupPercent float64,
	reserveDefaultOutput int,
) func(rc *models.RequestContext) (float64, bool) {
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
		effectivePrices := prices
		if rc.Metadata["billing_mode"] != models.BillingModeManaged && orgLookup != nil {
			if orgCfg := orgLookup(rc.Metadata[tenant.MetadataKeyOrgID]); orgCfg != nil {
				effectivePrices = orgPriceLookup(orgCfg, rc, prices)
			}
		}
		maxOut := 0
		if modelMaxOut != nil {
			maxOut = modelMaxOut(rc.Provider, model)
		}
		e := admission.WorstCase(rc, rc.Provider, model, effectivePrices, bps, billing.DefaultMaxOut(maxOut, reserveDefaultOutput))
		if e.Unpriced || !e.Priced {
			return 0, false
		}
		return billing.MicrosToUSD(e.Micros), true
	}
}

// orgPriceLookup resolves an organization's own BYOK pricing before falling
// back to base: cost_tracking.custom_pricing when cost tracking is enabled,
// else model_database.overrides merged field by field onto base.
func orgPriceLookup(orgCfg *tenant.OrgConfig, rc *models.RequestContext, base models.PriceLookup) models.PriceLookup {
	return func(providerID, model, endpointID string) (models.PriceCard, bool) {
		candidates := orgModelCandidates(rc, model)
		for _, m := range candidates {
			if cp := orgdb.CustomPrice(orgCfg, providerID, m); cp != nil {
				return orgdb.CustomCard(cp), true
			}
		}
		for _, m := range candidates {
			if ov := orgdb.Override(orgCfg, providerID, m); orgdb.HasPrice(ov) {
				var baseCard models.PriceCard
				if base != nil {
					baseCard, _ = base(providerID, m, endpointID)
				}
				return orgdb.PriceCard(ov, baseCard)
			}
		}
		if base == nil {
			return models.PriceCard{}, false
		}
		return base(providerID, model, endpointID)
	}
}

func orgModelCandidates(rc *models.RequestContext, model string) []string {
	var out []string
	add := func(m string) {
		if m == "" {
			return
		}
		for _, existing := range out {
			if existing == m {
				return
			}
		}
		out = append(out, m)
	}
	add(model)
	if rc != nil {
		add(rc.Model)
		add(rc.Metadata["model_alias"])
	}
	return out
}
