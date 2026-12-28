package cost

import (
	"log/slog"
	"slices"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// listPriceTiers are the names that an answer gives to a call at the listed price.
var listPriceTiers = []string{"", "auto", "default", models.ServiceTierStandard, "on_demand"}

// setPricedTier leaves in usage, the attempt's own copy, the service tier that prices a:
// the one that the answer names, for a call of an ordinary key on the organization's own
// provider key. A prepaid key, a key of the platform and a call on credits are priced at
// the listed price at every tier, like their holds. So is an answer from the cache,
// which no provider served again.
func setPricedTier(rc *models.RequestContext, a *models.Attempt, usage *models.Usage, serving bool) {
	if usage == nil {
		return
	}
	if usage.ServiceTier == "" && serving && rc.Response != nil {
		usage.ServiceTier = rc.Response.ServiceTier
	}
	if slices.Contains(listPriceTiers, usage.ServiceTier) || !recordedOnly(rc, a) || servedFromCache(rc) {
		usage.ServiceTier = ""
	}
}

// recordedOnly reports whether the cost of a is recorded and nobody pays it to us: an
// ordinary key on the organization's own provider key. A prepaid key is debited the cost,
// credits are charged, and the platform bills the work of its own keys.
func recordedOnly(rc *models.RequestContext, a *models.Attempt) bool {
	return a.CredentialType != models.CredentialManaged && rc.Metadata["billing_mode"] != models.BillingModeManaged &&
		!prepaidKey(rc) && !models.PlatformKey(rc)
}

// cardAtTier is card, the one that cardFor found for a in source, at the service tier
// of usage. Where the list has no price of the tier the listed price stays, and c says
// which tier it was. The organization's own price is the same at every tier.
func (p *Plugin) cardAtTier(rc *models.RequestContext, a *models.Attempt, usage *models.Usage, card models.PriceCard, source models.CostSource, c *attemptCost) models.PriceCard {
	c.unpricedTier = "" // of another list
	if usage == nil || usage.ServiceTier == "" || source == models.CostSourceOrgCustom {
		return card
	}
	db, table := p.listFor(rc, a, p.modelDB()), p.priceTableName(rc, a.Provider)
	if db != nil && source != models.CostSourceCatalog {
		for _, model := range catalogueNames(rc, a) {
			price, ok := p.pricer().ownKeyDB(db, a.Provider, model, endpointID(rc, a)).ProviderPricingAt(model, a.Provider, table, billingTime(rc))
			if !ok || price.InputPerToken == 0 {
				continue
			}
			if tiered, ok := price.CardAtServiceTier(card, usage.ServiceTier); ok {
				return tiered
			}
			break
		}
	}
	c.unpricedTier = models.TruncateRunes(usage.ServiceTier, 64)
	return card
}

// warnUnpricedTier logs, once per model and tier, that calls at a service tier are
// recorded at the listed price because the price list has none for the tier.
func (p *Plugin) warnUnpricedTier(rc *models.RequestContext, a *models.Attempt, c attemptCost) {
	if c.unpricedTier == "" || !c.priced || p.unpricedTierWarnedCount.Load() >= maxUnpricedWarnings {
		return
	}
	model := unpricedModel(rc, a)
	if _, seen := p.unpricedTierWarned.LoadOrStore(c.unpricedTier+"\x00"+model, struct{}{}); seen {
		return
	}
	p.unpricedTierWarnedCount.Add(1)
	slog.Warn("cost: the price list has no price of this service tier; its requests are recorded at the listed price",
		"model", model, "provider", a.Provider, "service_tier", c.unpricedTier, "request_id", rc.RequestID)
}
