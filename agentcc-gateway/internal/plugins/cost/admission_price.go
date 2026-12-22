package cost

import (
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// AdmissionPrice is the price a call to model on the org's own provider
// providerID will be recorded at, read before the call is sent so that a
// budget holds it at the price it is charged. priced is false when the call
// would be recorded as unpriced. A model stated to be free, by the catalogue
// or by the org, is priced and its card is ExplicitFree. The card of an
// endpoint charged by its own unit (an image, a character, a second) carries
// no price: only priced is meant there.
func (p *Plugin) AdmissionPrice(rc *models.RequestContext, providerID, model string) (card models.PriceCard, priced bool) {
	a := &models.Attempt{Provider: providerID, Model: model, CredentialType: models.CredentialBYOK}
	if priced, unit := p.unitPriced(rc, a); unit {
		return models.PriceCard{}, priced
	}
	card, source := p.cardFor(rc, a, false, false, nil)
	if source == models.CostSourceUnpriced && !p.isStatedFree(rc, a, nil) {
		return models.PriceCard{}, false
	}
	if free := card; !card.Billable() {
		free.ExplicitFree = true
		if free.Billable() {
			return free, true
		}
	}
	return card, true
}

// unitPriced reports whether an endpoint charged by its own unit has a price
// for a: the prices priceEndpoint reads once the units are known. unit is
// false for an endpoint priced by tokens.
func (p *Plugin) unitPriced(rc *models.RequestContext, a *models.Attempt) (priced, unit bool) {
	db := p.pricer().modelDB()
	switch endpoint := rc.EndpointType; {
	case endpoint == "image":
		var size, quality string
		if req := rc.ImageRequest; req != nil {
			size, quality = req.Size, req.Quality
		}
		if card, ok := p.pricer().injected(a.Provider, a.Model, endpointID(rc, a)); ok && card.Source != models.PriceSourceModelDB && card.Image > 0 {
			return true, true
		}
		_, priced = db.ImagePrice(a.Model, size, quality)
	case isSpeechEndpoint(endpoint):
		_, _, priced = p.unitCost(a, 0, func(pr unitPrices) float64 { return pr.perCharacter })
	case isAudioSecondsEndpoint(endpoint):
		_, _, priced = p.unitCost(a, 0, func(pr unitPrices) float64 { return pr.perSecond })
	case endpoint == "rerank":
		_, _, priced = p.rerankCost(rc, a)
	case endpoint == "ocr":
		_, _, priced = db.OCRPrices(a.Provider, a.Model)
	case endpoint == "search":
		_, _, priced = p.searchCost(rc)
	case endpoint == "video":
		// Priced by its own durable settlement, from a table not read here.
		priced = true
	default:
		return false, false
	}
	return priced, true
}
