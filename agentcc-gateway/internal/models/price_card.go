package models

import (
	"math"
	"slices"
)

// PriceSource says where a PriceCard came from.
type PriceSource string

const (
	PriceSourceCatalog   PriceSource = "catalog"
	PriceSourceModelDB   PriceSource = "modeldb"
	PriceSourcePriceCard PriceSource = "price_card"
	PriceSourceOrgCustom PriceSource = "org_custom"
)

// HalfDayWrites is how many times a 30-minute cache write of OpenAI one for 12 hours
// costs, for each model that is listed with both, December 2026.
const HalfDayWrites = 2

// PriceCard is what one endpoint charges, in USD per token (Prompt,
// Completion, CacheRead, CacheWrite, Reasoning) or per unit (Request, Image,
// WebSearch). A zero price means the endpoint does not charge for that line.
// SnapshotID names the catalog snapshot the card was read from, when it came
// from one.
type PriceCard struct {
	Prompt     float64
	Completion float64
	CacheRead  float64
	CacheWrite float64
	Request    float64
	Image      float64
	WebSearch  float64
	Reasoning  float64
	// CacheWrite1h is a cache write kept for one hour; Audio and AudioCache
	// are input audio tokens, ImageToken an input image token, and ImageOutput
	// and AudioOutput generated tokens.
	CacheWrite1h float64
	Audio        float64
	AudioCache   float64
	ImageToken   float64
	ImageOutput  float64
	AudioOutput  float64
	// UnknownPrice says the source also lists a price that the gateway cannot
	// read, so these lines are not the whole price and never a free one.
	UnknownPrice bool
	// Steps are the cards for a long prompt or a time of day (At, Reachable).
	Steps      *PriceSteps `json:",omitempty"`
	Source     PriceSource
	SnapshotID string
	// ExplicitFree is trusted catalogue evidence, never a client assertion.
	ExplicitFree bool `json:"-"`
	// OwnKey marks the price of a call on the org's own key, whose estimate
	// takes a long-prompt step by the gateway's own token count
	// (billing.Reachable), not by the most the prompt can hold.
	OwnKey bool `json:"-"`
	// Inclusive is admission-only; tokenCost must never settle it.
	Inclusive *InclusivePrice `json:"-"`
	// InputImage says Image is the catalogue's price per input image: the
	// model lists no output image price, which Image would otherwise hold.
	InputImage bool `json:"-"`
	// AlsoInputImage says the model lists a price per input image too, which
	// Image, its output image price, does not show.
	AlsoInputImage bool `json:"-"`
	// ImagePerToken says Image is a price per token of an image, as OpenRouter
	// lists it: never the price of a whole one.
	ImagePerToken bool `json:"-"`
}

// Billable reports whether this card represents a chat charge without a
// provider cost report. Image counts need a richer reservation and estimate.
func (p PriceCard) Billable() bool {
	if p.Inclusive != nil {
		return true
	} // bounded by inclusive.Bound, never tokenCost
	if !p.representable() {
		return false
	}
	if p.Steps != nil {
		for _, s := range p.Steps.List {
			if !s.Card.representable() {
				return false
			}
		}
	}
	if p.Prompt > 0 || p.Completion > 0 || p.Request > 0 {
		return true
	}
	if !p.ExplicitFree || p.UnknownPrice || p.Steps != nil {
		return false
	}
	for _, v := range p.lines() {
		if v != 0 {
			return false
		}
	}
	return true
}

// representable reports whether every line is a usable price, with none per
// image.
func (p PriceCard) representable() bool {
	if p.Image != 0 {
		return false
	}
	return p.finiteNonNegativeLines()
}

func (p PriceCard) finiteNonNegativeLines() bool {
	const maxPrice = float64(math.MaxInt64/2) / 1e6
	if p.Image < 0 || p.Image > maxPrice || math.IsNaN(p.Image) || math.IsInf(p.Image, 0) {
		return false
	}
	for _, v := range p.lines() {
		if v < 0 || v > maxPrice || math.IsNaN(v) || math.IsInf(v, 0) {
			return false
		}
	}
	return true
}

// ImageBillable reports whether p is a dedicated per-image price card (not a
// per-image-token rate and not a mixed chat+image token card) that can reserve
// and settle /v1/images/generations without a provider cost report.
func (p PriceCard) ImageBillable() bool {
	if p.Image <= 0 || p.ImagePerToken || p.Prompt != 0 || p.Completion != 0 || !p.finiteNonNegativeLines() {
		return false
	}
	if p.Steps != nil {
		for _, s := range p.Steps.List {
			if !s.Card.finiteNonNegativeLines() {
				return false
			}
		}
	}
	return true
}

// AudioBillable reports whether p is a dedicated per-second audio price card
// that can reserve and settle audio transcription/translation calls.
func (p PriceCard) AudioBillable() bool {
	if p.Audio <= 0 || p.Prompt != 0 || p.Completion != 0 || p.Image != 0 || !p.finiteNonNegativeLines() {
		return false
	}
	if p.Steps != nil {
		for _, s := range p.Steps.List {
			if !s.Card.finiteNonNegativeLines() {
				return false
			}
		}
	}
	return true
}

// BillableForEndpoint reports whether p can reserve and settle calls on
// endpoint without a provider cost report. Chat and token endpoints keep the
// strict Billable() invariant (rejecting scalar Image prices unless inclusive);
// non-chat endpoints require the price dimension matching their billing unit.
func (p PriceCard) BillableForEndpoint(endpoint string) bool {
	switch endpoint {
	case "image", "images", "images.generations":
		if p.ImagePerToken {
			return false
		}
		return p.ImageBillable() || (p.Image == 0 && p.Billable())
	case "embedding", "embeddings":
		return p.Billable() && (p.Prompt > 0 || p.Request > 0 || p.ExplicitFree)
	case "speech", "speech_stream", "audio.speech":
		return p.Billable() && (p.Request > 0 || (p.Prompt > 0 && p.Completion == 0) || p.ExplicitFree)
	case "transcription", "translation", "audio.transcriptions", "audio.translations":
		return p.AudioBillable() || (p.Billable() && (p.Audio > 0 || p.Request > 0 || (p.Prompt > 0 && p.Completion > 0) || p.ExplicitFree))
	case "rerank":
		return p.Billable() && (p.Request > 0 || (p.Prompt > 0 && p.Completion == 0) || p.ExplicitFree)
	default:
		return p.Billable()
	}
}

// lines is every price of the card but the one per image.
func (p PriceCard) lines() [13]float64 {
	return [13]float64{p.Prompt, p.Completion, p.CacheRead, p.CacheWrite, p.Request, p.WebSearch, p.Reasoning,
		p.CacheWrite1h, p.Audio, p.AudioCache, p.ImageToken, p.ImageOutput, p.AudioOutput}
}

// BeyondText reports whether the card has a price that is not for text: audio,
// image tokens, a one-hour cache write or one the gateway cannot read. A call on
// an own key is priced from the gateway's own table then, when that has the model.
// Image is not one of them: the gateway could always read it, and its caps refuse
// such a card.
func (p PriceCard) BeyondText() bool {
	return p.UnknownPrice || max(p.CacheWrite1h, p.Audio, p.AudioCache, p.ImageToken, p.ImageOutput, p.AudioOutput) > 0
}

// WithoutImage is the card, and each of its steps, without the price per image.
func (p PriceCard) WithoutImage() PriceCard {
	p.Image = 0
	if p.Steps != nil {
		steps := slices.Clone(p.Steps.List) // cards share their steps
		for i := range steps {
			steps[i].Card.Image = 0
		}
		p.Steps = &PriceSteps{List: steps}
	}
	return p
}

// Clone owns the optional exact-decimal quote as well as its scalar card.
func (p PriceCard) Clone() PriceCard {
	if p.Inclusive != nil {
		q := *p.Inclusive
		p.Inclusive = &q
	}
	return p
}

// PriceLookup returns the price card for model served by providerID through
// endpointID ("" when the provider has no endpoint ids), and false when it has
// none. The gateway injects one at startup (plan G0b contract g); consumers
// read it at call time and never import its provider.
type PriceLookup func(providerID, model, endpointID string) (PriceCard, bool)
