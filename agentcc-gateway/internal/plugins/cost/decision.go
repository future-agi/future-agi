package cost

import (
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/modeldb/orgdb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// decisionCard returns the card a decision call (EndpointType "decision") is
// priced on, and the cost source it records.
//
// A BYOK decision call runs on the caller's own provider key, so the org's own
// cost_tracking.custom_pricing entry under any name the call goes by wins
// (org_custom), else the model database's "decision:" price
// (modeldb.DecisionPricing), else unpriced.
//
// A managed decision call runs on Future AGI's credentials and bills managed
// credits: it NEVER reads orgCfg.CostTracking.CustomPricing (anti-tampering),
// staying pinned to Future AGI's admitted card (endpoint set, reserve card, or
// modeldb decision price).
//
// It never reads a chat price: not the price card or model database entry of
// a chat model with the same name, not the org's model_database override
// (a chat override), not the requested-model fallback. A decision model can
// share a chat model's name (gpt-6-luna is both) at another price.
func (p *Plugin) decisionCard(rc *models.RequestContext, a *models.Attempt, serving, managed bool, usage *models.Usage) (models.PriceCard, models.CostSource) {
	if managed {
		if card, source, ok := endpointSetCard(rc, a, serving); ok {
			return card, source
		}
		if a.Pricing != nil && a.Pricing.ReservePrice != nil {
			card := a.Pricing.ReservePrice
			return *card, costSourceOf(card.Source)
		}
		if a.Pricing == nil && serving && rc.Billing.ReservePrice != nil {
			return *rc.Billing.ReservePrice, costSourceOf(rc.Billing.ReservePrice.Source)
		}
	} else if p.tenantStore != nil {
		if orgCfg := p.tenantStore.Get(rc.Metadata[tenant.MetadataKeyOrgID]); orgCfg != nil {
			for _, m := range orgDecisionNames(rc) {
				if cp := orgdb.CustomPrice(orgCfg, a.Provider, m); cp != nil {
					if usage != nil {
						usage.Cost = nil // usage is the attempt's own copy; the org's price is its own accounting
					}
					return orgdb.CustomCard(cp), models.CostSourceOrgCustom
				}
			}
		}
	}
	if db := p.pricer().modelDB(); db != nil {
		// Every name the call goes by at once (modeldb.DecisionPricingAny):
		// an operator's override on any of them wins over a bundled price,
		// and an exact name over a normalized Jev name.
		if pricing, ok := db.DecisionPricingAny(decisionModelNames(rc)...); ok {
			return models.PriceCard{
				Prompt:     pricing.InputPerToken,
				Completion: pricing.OutputPerToken,
				Source:     models.PriceSourceModelDB,
			}, models.CostSourceModelDB
		}
	}
	return models.PriceCard{}, models.CostSourceUnpriced
}

// orgDecisionNames is the order an org's custom decision prices are looked
// up in. It does not depend on the form of the vendor's answer: a resolved
// name counts first only when it is a name of its own (a dated release such
// as "typesafe/jev-1.13-20260917"), not when the answer left the model out
// (ResolvedModel is then the upstream name) or echoed a name the call was
// sent as. Then GET /v1/decisions/models's order for the entry
// (newDecisionModel): the provider-qualified upstream name the listing shows
// as the id, then the upstream name. Only then the caller's own name, which
// for a call by the listed id or the configured name is one of those two;
// then the remaining names of decisionModelNames.
func orgDecisionNames(rc *models.RequestContext) []string {
	names := make([]string, 0, 6)
	add := func(name string) {
		if name != "" && !slices.Contains(names, name) {
			names = append(names, name)
		}
	}
	upstream := ""
	if rc.DecisionRequest != nil {
		upstream = rc.DecisionRequest.UpstreamModel
	}
	if rc.ResolvedModel != upstream && rc.ResolvedModel != rc.Model {
		add(rc.ResolvedModel)
	}
	if rc.Provider != "" && upstream != "" {
		// The listing's id is always the provider plus the name sent
		// upstream, even when that name starts with the provider's own
		// prefix ("openrouter/openrouter/auto").
		add(rc.Provider + "/" + upstream)
	}
	add(upstream)
	add(rc.Model)
	for _, name := range decisionModelNames(rc) {
		add(name)
	}
	return names
}

// decisionModelNames lists the names a decision call's model goes by: the
// model the vendor reports, the one it was sent, the one the caller named,
// and the provider-qualified id GET /v1/decisions/models lists and prices
// ("typesafe/jev-latest"), so a bare "jev-latest" is charged the price the
// listing shows.
func decisionModelNames(rc *models.RequestContext) []string {
	names := make([]string, 0, 5)
	add := func(name string) {
		if name != "" && !slices.Contains(names, name) {
			names = append(names, name)
		}
	}
	add(rc.ResolvedModel)
	upstream := ""
	if rc.DecisionRequest != nil {
		upstream = rc.DecisionRequest.UpstreamModel
		add(upstream)
	}
	add(rc.Model)
	if rc.Provider != "" {
		for _, m := range []string{upstream, rc.Model} {
			if m != "" && !strings.HasPrefix(m, rc.Provider+"/") {
				add(rc.Provider + "/" + m)
			}
		}
	}
	return names
}
