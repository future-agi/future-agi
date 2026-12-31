package cost

import (
	"strconv"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// PriceBasis is what a call's price is known on before it is sent.
type PriceBasis int

const (
	// NoPrice: the call would be recorded as unpriced.
	NoPrice PriceBasis = iota
	// PerToken: Admission.Card prices the call's tokens.
	PerToken
	// WholeCall: Admission.USD is the cost, for an endpoint charged by a unit
	// the request holds (images, characters, search units, a query).
	WholeCall
	// AfterTheCall: the call has a price, and only its answer tells the units
	// (seconds, pages, tokens of a picture) or the price itself (a cost the provider states).
	AfterTheCall
)

// Admission is the price of a call before it is sent.
type Admission struct {
	Basis PriceBasis
	// Card is set for PerToken; ExplicitFree on a model stated to be free, by
	// the catalogue or by the org.
	Card models.PriceCard
	// Tiered, when set, is the cost of a call of that size where the model's
	// rates depend on the prompt's length, which Card's do not show; ok is
	// false when Card prices it.
	Tiered func(promptTokens, completionTokens int) (usd float64, ok bool)
	// Written, set with it, is the most for a prompt of up to that size that is all
	// written to the cache, for one hour or for 12 when said so. Card does not show
	// each of these rates. It is 0 when only Card prices such a call.
	Written func(promptTokens, completionTokens int, hour, halfDay bool) (usd float64)
	// USD is set for WholeCall.
	USD float64
}

// AdmissionPrice is the price an attempt of kind, for model on the org's own
// provider providerID, will be recorded at, read before it is sent so that a
// budget holds it at the price it is charged. It runs the price lookups of
// priceAttempt, in their order, on a request whose answer names the model it
// was sent; but a price of the second list, or the list price of the model's
// vendor, comes before a cost that only the answer of a provider that is not a
// trusted vendor states, since it says how much to hold.
func (p *Plugin) AdmissionPrice(rc *models.RequestContext, kind models.AttemptKind, providerID, model string) Admission {
	// A copy, since attempts can start at once: only what the lookups read.
	ahead := &models.RequestContext{
		Model: rc.Model, RequestedModel: rc.RequestedModel, ResolvedModel: model, Provider: providerID, EndpointType: rc.EndpointType,
		StartTime: rc.StartTime, Request: rc.Request, PassThrough: rc.PassThrough,
		EmbeddingRequest: rc.EmbeddingRequest, ImageRequest: rc.ImageRequest, SpeechRequest: rc.SpeechRequest,
		RerankRequest: rc.RerankRequest, SearchRequest: rc.SearchRequest, DecisionRequest: rc.DecisionRequest,
		Metadata: make(map[string]string, len(rc.Metadata)+1),
	}
	for k, v := range rc.Metadata {
		ahead.Metadata[k] = v
	}
	sent := []models.Attempt{{Kind: kind, Provider: providerID, Model: model, CredentialType: models.CredentialBYOK}}
	markFallbackHops(ahead, sent, 0)
	a := &sent[0]
	priced, unit := p.listedPrice(ahead, a)
	if priced.Basis != NoPrice {
		return priced
	}
	if !prepaidKey(ahead) {
		if second := p.secondPricer(ahead, a, unit); second != nil {
			if priced, _ := second.listedPrice(ahead, a); priced.Basis != NoPrice {
				return priced
			}
		}
	}
	// Any other provider that may state a cost holds nothing: many serve
	// models that cost nothing, whose calls would take the room of paid ones.
	if !unit && readsReportedCost(rc.EndpointType) && p.reportedVendor(ahead) != "" {
		return Admission{Basis: AfterTheCall}
	}
	if !unit {
		if priced, _ := p.listPricer().listedPrice(ahead, a); priced.Basis != NoPrice {
			return priced
		}
	}
	return Admission{}
}

// listedPrice is AdmissionPrice from the org's own prices and p's price list;
// unit reports whether the endpoint is charged by its own unit.
func (p *Plugin) listedPrice(ahead *models.RequestContext, a *models.Attempt) (priced Admission, unit bool) {
	if priced, unit = p.admissionUnits(ahead, a); unit {
		return priced, true
	}
	card, source := p.cardFor(ahead, a, true, false, nil)
	perToken := ahead.EndpointType != "decision" && ahead.EndpointType != "embedding" // as priceAttempt
	if source == models.CostSourceUnpriced && perToken {
		card, source = p.borrowedCard(ahead, a)
	}
	if source == models.CostSourceUnpriced && !p.isStatedFree(ahead, a, nil) {
		return Admission{}, false
	}
	// A model for chat can be listed with a price for an image it makes. No
	// estimate is made from such a card, so a call for text is held at the rest
	// of it. An image model is not: its tokens are a small part of its cost.
	if text := card; perToken && card.Image > 0 && p.listedForChat(ahead, a) {
		if text = text.WithoutImage(); text.Billable() {
			card = text
		}
	}
	if free := card; !card.Billable() {
		free.ExplicitFree = true
		if free.Billable() {
			card = free
		}
	}
	card.OwnKey = true
	priced = Admission{Basis: PerToken, Card: card}
	if perToken {
		priced.Tiered = func(promptTokens, completionTokens int) (float64, bool) {
			usage := &models.Usage{PromptTokens: promptTokens, CompletionTokens: completionTokens}
			usd, ok, _ := p.priceBYOKModelDBOrOrg(ahead, a, usage, card, source)
			return usd, ok
		}
		priced.Written = func(promptTokens, completionTokens int, hour, halfDay bool) float64 {
			opts := modeldb.CostOptions{WriteTokens: promptTokens, Most: true, HalfDay: halfDay}
			if (hour || halfDay) && longWritePriced(ahead, hour) {
				opts.HourWriteTokens = promptTokens
			}
			usd, _, _ := p.priceBYOKTokens(ahead, a, promptTokens, completionTokens, opts, card, source)
			return usd
		}
	}
	return priced, false
}

// listedForChat reports whether the price list has a's model as one for chat.
func (p *Plugin) listedForChat(rc *models.RequestContext, a *models.Attempt) bool {
	db := p.listFor(rc, a, p.modelDBFor(rc))
	if db == nil {
		return false
	}
	for _, model := range catalogueNames(rc, a) {
		// Some models are listed only under their provider's name.
		if info, ok := db.Get(db.PriceKey(model, a.Provider, p.priceTableName(rc, a.Provider))); ok {
			return info.Mode == modeldb.ModeChat || info.Mode == modeldb.ModeRealtime
		}
	}
	return false
}

// admissionUnits is AdmissionPrice for an endpoint charged by its own unit
// (priceEndpoint); unit is false for one priced by tokens.
func (p *Plugin) admissionUnits(rc *models.RequestContext, a *models.Attempt) (priced Admission, unit bool) {
	unknown := false
	switch endpoint := rc.EndpointType; {
	case isSpeechEndpoint(endpoint):
		if unknown = rc.SpeechRequest == nil; !unknown {
			rc.Metadata["input_characters"] = strconv.Itoa(rc.SpeechRequest.Characters())
		}
	case isAudioSecondsEndpoint(endpoint):
		unknown = true
		rc.Metadata["audio_seconds"] = "0" // enough to find the price
	case endpoint == "ocr":
		unknown = true
		rc.OCRResponse = &models.OCRResponse{}
	}
	usd, _, ok, unit := p.priceEndpoint(rc, a)
	if !ok && rc.EndpointType == "image" {
		// The table has no price for this size and quality, but the model can have one for
		// the tokens that the answer reports.
		rc.ImageResponse = &models.ImageResponse{Usage: &models.ImageUsage{OutputTokens: 1}}
		usd, _, ok, unit = p.priceEndpoint(rc, a)
		rc.ImageResponse = nil
		unknown = true
	}
	switch {
	case !unit || !ok:
		return Admission{}, unit
	case unknown:
		return Admission{Basis: AfterTheCall}, true
	}
	return Admission{Basis: WholeCall, USD: usd}, true
}

// borrowedCard is the card of a model that has no entry under the name a sends
// or under a's provider, but that priceBYOKModelDBOrOrg still finds a price
// for: a Claude model written with a dot, or another vendor's model.
func (p *Plugin) borrowedCard(rc *models.RequestContext, a *models.Attempt) (models.PriceCard, models.CostSource) {
	db := p.listFor(rc, a, p.modelDB())
	for _, model := range catalogueNames(rc, a) {
		if price, ok := db.ProviderPricingAt(model, a.Provider, p.priceTableName(rc, a.Provider), billingTime(rc)); ok && price.InputPerToken > 0 {
			card := models.PriceCard{Prompt: price.InputPerToken, Completion: price.OutputPerToken, Source: models.PriceSourceModelDB}
			return scaleCard(card, p.aliasFactor(rc)), models.CostSourceModelDB
		}
	}
	return models.PriceCard{}, models.CostSourceUnpriced
}
