package cost

import (
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Values of Metadata["cost_fallback"].
const (
	// FallbackCatalogue is the second price list (SetFallbackModelDB).
	FallbackCatalogue = "catalogue"
	// FallbackResponse is the usage.cost in the provider's own response
	// (SetStatedCostProviders).
	FallbackResponse = "response"
)

// SetFallbackModelDB gives the plugin a second price list. A BYOK attempt is
// priced from it only when the model database has no price for the model.
func (p *Plugin) SetFallbackModelDB(db func() *modeldb.ModelDB) { p.fallbackDB = db }

// SetStatedCostProviders gives the plugin whether the provider that served a
// request may have its response's usage.cost recorded. That cost is used only
// for a BYOK attempt neither price list prices.
func (p *Plugin) SetStatedCostProviders(f func(rc *models.RequestContext) bool) { p.statedCost = f }

// prepaidKey reports whether rc's key is a managed key with its own prepaid
// balance, told apart as credits managedKey does. Credits debits it the
// request's cost in any billing mode, so neither the second price list nor a cost
// that a response states prices its calls. The list price does (priceAtListPrice).
func prepaidKey(rc *models.RequestContext) bool {
	return rc.Metadata["key_type"] == "managed" && rc.Metadata["auth_key_id"] != ""
}

// modelDBFor is the price list for the tokens of rc's own-key calls. A prepaid
// key pays what it was sold at (modeldb.ForPrepaidKeys), as at every service tier
// (setPricedTier).
func (p *Plugin) modelDBFor(rc *models.RequestContext) *modeldb.ModelDB {
	if prepaidKey(rc) {
		return p.modelDB().ForPrepaidKeys()
	}
	return p.modelDB()
}

// longWritePriced reports whether the cache writes of rc that live longer than the
// others, an hour (hour) or else half a day, have a price of their own. A prepaid key
// pays that of an hour only for a Messages request that Anthropic gets as it was
// written; everywhere else it pays all writes alike.
func longWritePriced(rc *models.RequestContext, hour bool) bool {
	return !prepaidKey(rc) || hour && rc.EndpointType == "anthropic_messages" && rc.PassThrough != nil
}

// priceAfterMiss prices into c the BYOK attempt a that nothing else priced:
// from the second price list, else at the cost its response states. It
// returns false, and leaves c as it was, when neither has one.
//
// listSource is what the first price list answered. The second is read only
// when that is unpriced: a card the first list has but could not apply (its
// image price, say) is not a miss, and the second list could drop the part
// that made it inapplicable.
func (p *Plugin) priceAfterMiss(rc *models.RequestContext, a *models.Attempt, usage *models.Usage, listSource models.CostSource, serving, modality bool, orgPricing *tenant.CostTrackingConfig, c *attemptCost) bool {
	if listSource == models.CostSourceUnpriced && p.priceFromFallbackDB(rc, a, usage, serving, modality, orgPricing, c) {
		if rc.Metadata[MetadataFallback] == "" { // the budget must see any stated cost in the total
			rc.Metadata[MetadataFallback] = FallbackCatalogue
		}
		return true
	}
	if !serving {
		return false // the response is not this attempt's
	}
	usd, ok := p.responseCost(rc, a)
	if !ok {
		return false
	}
	c.reportedUSD = usd * p.aliasFactor(rc)
	c.upstream = usdToMicros(c.reportedUSD)
	c.billed, c.landed = c.upstream, 0
	c.source, c.priced, c.unpricedTier = models.CostSourceProviderReported, true, ""
	rc.Metadata[MetadataReportedUnit] = UnitUSD
	rc.Metadata[MetadataFallback] = FallbackResponse
	return true
}

// priceFromFallbackDB prices a from the second list with the code that prices
// it from the first, so cache rates, long-context tiers, provider names,
// aliases and server-tool fees apply alike. A model that list states as free
// is recorded as the first list's are: from the catalogue, without a cost.
func (p *Plugin) priceFromFallbackDB(rc *models.RequestContext, a *models.Attempt, usage *models.Usage, serving, modality bool, orgPricing *tenant.CostTrackingConfig, c *attemptCost) bool {
	second := p.secondPricer(rc, a, modality)
	if second == nil {
		return false
	}

	priced := *c
	if modality {
		usd, source, ok, _ := second.priceEndpoint(rc, a)
		if !ok {
			return false
		}
		priced.upstream = usdToMicros(usd)
		priced.billed, priced.source, priced.priced = priced.upstream, source, true
		*c = priced
		return true
	}
	if !serving && p.isStatedFree(rc, a, orgPricing) {
		return false // checked by priceAttempt for the attempt that served
	}
	card, source := second.cardFor(rc, a, serving, false, usage)
	if priced.priced = second.priceTokens(rc, a, usage, card, source, false, &priced); !priced.priced {
		if !second.isStatedFree(rc, a, nil) {
			return false
		}
		priced.upstream, priced.billed, priced.landed, priced.source = 0, 0, 0, models.CostSourceModelDB
	}
	*c = priced
	return true
}

// secondPricer is a plugin that prices from the second list alone an attempt
// the first has no price for, or nil when a is not to be priced from it.
func (p *Plugin) secondPricer(rc *models.RequestContext, a *models.Attempt, modality bool) *Plugin {
	if p.fallbackDB == nil {
		return nil
	}
	if modality {
		// A unit price of 0 an operator set reads as no price, so here any
		// entry in the first list counts as its answer. A managed provider's
		// listing is not one: it has no price for these units.
		for _, model := range modelCandidates(rc, a.Model) {
			if _, listed := p.pricer().modelDB().WithoutManaged().ForProvider(a.Provider, model); listed {
				return nil
			}
		}
	}
	return p.pricerOn(p.fallbackDB())
}

// priceAtListPrice prices into c the BYOK attempt a that has no price for its
// provider, not in the second list nor in its response, at the list price of the
// model's vendor (modeldb.WithListPrices). Left unpriced, the call would count
// nothing toward a budget or a key's spend limit. It returns false, and leaves c
// as it was, when the list has no such price.
func (p *Plugin) priceAtListPrice(rc *models.RequestContext, a *models.Attempt, usage *models.Usage, serving bool, c *attemptCost) bool {
	lender, priced := p.listPricer(), *c
	card, source := lender.cardFor(rc, a, serving, false, usage)
	if priced.priced = lender.priceTokens(rc, a, usage, card, source, false, &priced); !priced.priced {
		return false
	}
	*c = priced
	return true
}

// listPricer is a plugin that prices from the price list with the list prices
// of other vendors than the provider.
func (p *Plugin) listPricer() *Plugin {
	return p.pricerOn(p.modelDB().WithoutManaged().WithListPrices())
}

// pricerOn is a plugin that prices from db as p does, without the org's prices.
func (p *Plugin) pricerOn(db *modeldb.ModelDB) *Plugin {
	other := New(true, func() *modeldb.ModelDB { return db }, nil, p.aliasCostFactors)
	other.priceTables, other.vendors = p.priceTables, p.vendors
	return other
}

// responseCost is the cost in USD that a's response states in usage.cost, a
// JSON number from 0 to MaxReportedCostUSD, when the provider that served it
// may state one (SetStatedCostProviders). A cost is not read from a cached
// answer, which no provider served; from a stream that later contradicted it;
// or when is_byok is true, since usage.cost is then only OpenRouter's fee.
func (p *Plugin) responseCost(rc *models.RequestContext, a *models.Attempt) (float64, bool) {
	if p.statedCost == nil || servedFromCache(rc) || !p.statedCost(rc) {
		return 0, false
	}
	// applyVendorCost took the cost off the attempt's copy of the usage.
	u := attemptUsage(rc, a, true)
	if u == nil || u.CostContested() {
		return 0, false
	}
	extra := reportedExtra(u)
	if isTrue(extra["is_byok"]) {
		return 0, false
	}
	usd, ok := nonNegativeNumber(extra["cost"])
	return usd, ok && usd <= MaxReportedCostUSD
}
