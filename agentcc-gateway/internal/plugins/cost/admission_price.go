package cost

import (
	"strconv"
	"unicode/utf8"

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
	// (seconds, pages) or the price itself (a vendor's stated cost).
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
	// USD is set for WholeCall.
	USD float64
}

// AdmissionPrice is the price an attempt of kind, for model on the org's own
// provider providerID, will be recorded at, read before it is sent so that a
// budget holds it at the price it is charged. It runs the price lookups of
// priceAttempt, in their order, on a request whose answer names the model it
// was sent.
func (p *Plugin) AdmissionPrice(rc *models.RequestContext, kind models.AttemptKind, providerID, model string) Admission {
	// A copy, since attempts can start at once: only what the lookups read.
	ahead := &models.RequestContext{
		Model: rc.Model, ResolvedModel: model, Provider: providerID, EndpointType: rc.EndpointType,
		StartTime: rc.StartTime, Request: rc.Request, PassThrough: rc.PassThrough,
		EmbeddingRequest: rc.EmbeddingRequest, ImageRequest: rc.ImageRequest, SpeechRequest: rc.SpeechRequest,
		RerankRequest: rc.RerankRequest, SearchRequest: rc.SearchRequest, DecisionRequest: rc.DecisionRequest,
		Metadata: make(map[string]string, len(rc.Metadata)+1),
	}
	for k, v := range rc.Metadata {
		ahead.Metadata[k] = v
	}
	a := &models.Attempt{Kind: kind, Provider: providerID, Model: model, CredentialType: models.CredentialBYOK}
	if priced, unit := p.admissionUnits(ahead, a); unit {
		return priced
	}
	card, source := p.cardFor(ahead, a, true, false, nil)
	if source == models.CostSourceUnpriced && !p.isStatedFree(ahead, a, nil) {
		if readsReportedCost(rc.EndpointType) && p.reportedVendor(ahead) != "" {
			return Admission{Basis: AfterTheCall}
		}
		return Admission{}
	}
	if free := card; !card.Billable() {
		free.ExplicitFree = true
		if free.Billable() {
			card = free
		}
	}
	priced := Admission{Basis: PerToken, Card: card}
	if e := rc.EndpointType; e != "decision" && e != "embedding" { // as priceAttempt
		priced.Tiered = func(promptTokens, completionTokens int) (float64, bool) {
			usage := &models.Usage{PromptTokens: promptTokens, CompletionTokens: completionTokens}
			usd, ok, _ := p.priceBYOKModelDBOrOrg(ahead, a, usage, card, source)
			return usd, ok
		}
	}
	return priced
}

// admissionUnits is AdmissionPrice for an endpoint charged by its own unit
// (priceEndpoint); unit is false for one priced by tokens.
func (p *Plugin) admissionUnits(rc *models.RequestContext, a *models.Attempt) (priced Admission, unit bool) {
	unknown := false
	switch endpoint := rc.EndpointType; {
	case isSpeechEndpoint(endpoint):
		if unknown = rc.SpeechRequest == nil; !unknown {
			rc.Metadata["input_characters"] = strconv.Itoa(utf8.RuneCountInString(rc.SpeechRequest.Input))
		}
	case isAudioSecondsEndpoint(endpoint):
		unknown = true
		rc.Metadata["audio_seconds"] = "0" // enough to find the price
	case endpoint == "ocr":
		unknown = true
		rc.OCRResponse = &models.OCRResponse{}
	}
	usd, _, ok, unit := p.priceEndpoint(rc, a)
	switch {
	case !unit || !ok:
		return Admission{}, unit
	case unknown:
		return Admission{Basis: AfterTheCall}, true
	}
	return Admission{Basis: WholeCall, USD: usd}, true
}
