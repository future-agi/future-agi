package catalog

import (
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ManagedBillable reports whether the exact listing has a supported price
// for both reservation and settlement, including an interrupted stream.
// Endpoint lists must contain at least one supported card; request policy
// narrows that set further before dispatch. It never changes BYOK resolution.
func (m *Model) ManagedBillable(source string) bool {
	if m == nil || m.RouterCreditRefusal() != "" {
		return false
	}
	if m.InclusivePrice(source) != nil {
		return true // endpoint policy still narrows the route before dispatch
	}
	mode := m.EffectiveMode()
	if !m.Priced() || !supportedCardFor(m.Prices, m.PriceTiers, m.ExplicitlyFree(source), source, mode) {
		return false
	}
	if len(m.Endpoints) == 0 {
		return true
	}
	for i := range m.Endpoints {
		if m.Endpoints[i].ManagedBillableForMode(m.ID, mode) {
			return true
		}
	}
	return false
}

// ExplicitlyFree requires a current listing from OpenRouter's authoritative
// catalogue, its provider-defined free offering id, and an all-zero card.
// A caller-supplied suffix, an unlisted id, or a zero card from another
// source is not evidence. Parsers mark absent or malformed prices Unpriced.
func (m *Model) ExplicitlyFree(source string) bool {
	return m != nil && m.Priced() && freeOffering(source, m.ID) && m.Prices == (Prices{}) && len(m.PriceTiers) == 0
}

func freeOffering(source, id string) bool {
	return source == SourceOpenRouter && (strings.HasSuffix(id, ":free") || id == "openrouter/free")
}

// ManagedBillable applies the same representation rule to a selected endpoint.
// Dedicated per-image and per-second audio endpoints (on sources quoting
// whole-image or per-second rates) are billable alongside standard token and
// per-request cards; chat callers still enforce card.BillableForEndpoint at
// route admission so chat never admits an image-only or audio-only card.
// A free endpoint must belong to a listed free offering on its own source.
func (e *Endpoint) ManagedBillable(model string) bool {
	if e == nil || routerCreditRefusal(model) != "" || e.DynamicPrice || e.Unpriced {
		return false
	}
	free := freeOffering(e.Source, model) && e.Prices == (Prices{})
	card := e.Prices.Card(e.PriceTiers)
	card.ExplicitFree = free
	switch e.Source {
	case SourceVercel, SourcePriceCard:
	default:
		card.ImagePerToken = card.Image > 0
	}
	return card.Billable() || card.ImageBillable() || card.AudioBillable()
}

// ManagedBillableForMode applies the modality-aware representation rule to a
// selected endpoint.
func (e *Endpoint) ManagedBillableForMode(model string, mode modeldb.ModelMode) bool {
	return e != nil && routerCreditRefusal(model) == "" && !e.DynamicPrice && !e.Unpriced && supportedCardFor(e.Prices, e.PriceTiers,
		freeOffering(e.Source, model) && e.Prices == (Prices{}), e.Source, mode)
}

func supportedCardFor(p Prices, tiers []PriceTier, free bool, source string, mode modeldb.ModelMode) bool {
	card := p.Card(tiers)
	card.ExplicitFree = free
	switch source {
	case SourceVercel, SourcePriceCard:
	default:
		card.ImagePerToken = card.Image > 0
	}
	if card.Billable() {
		return true
	}
	switch mode {
	case modeldb.ModeImageGeneration:
		return card.ImageBillable()
	case modeldb.ModeAudioTranscription:
		return card.AudioBillable()
	}
	return false
}

// Card preserves every supported price dimension, and the steps, for
// reservation and settlement.
func (p Prices) Card(tiers []PriceTier) models.PriceCard {
	card := models.PriceCard{Prompt: p.Prompt, Completion: p.Completion,
		CacheRead: p.CacheRead, CacheWrite: p.CacheWrite, Request: p.Request,
		Image: p.Image, WebSearch: p.WebSearch, Reasoning: p.Reasoning,
		CacheWrite1h: p.CacheWrite1h, Audio: p.Audio, AudioCache: p.AudioCache,
		ImageToken: p.ImageToken, ImageOutput: p.ImageOutput, AudioOutput: p.AudioOutput, UnknownPrice: p.UnknownPrice}
	if len(tiers) != 0 {
		steps := make([]models.PriceStep, len(tiers))
		for i, t := range tiers {
			steps[i] = models.PriceStep{MinPromptTokens: t.MinPromptTokens, UTCStart: t.UTCStart, UTCEnd: t.UTCEnd,
				UTCDays: t.UTCDays, UnknownCondition: t.UnknownCondition, Card: t.Prices.Card(nil)}
		}
		card.Steps = &models.PriceSteps{List: steps}
	}
	return card
}

// completePricing distinguishes an explicit zero quote from an omitted,
// malformed or non-finite price line. A line the gateway does not know leaves
// the quote complete only next to a known charge: alone it cannot be priced.
func completePricing(raw map[string]any) bool {
	if len(raw) == 0 {
		return false
	}
	_, prompt := number(raw["prompt"])
	_, completion := number(raw["completion"])
	fee, request := number(raw["request"])
	// Token-priced offers must quote both dimensions, including explicit
	// zero. A positive per-request-only card is a separate supported shape;
	// it cannot repair a half-present token pair.
	_, hasPrompt := raw["prompt"]
	_, hasCompletion := raw["completion"]
	requestOnly := !hasPrompt && !hasCompletion && request && fee > 0
	if !(prompt && completion) && !requestOnly {
		return false
	}
	if base, _, dynamic := parsePricing(raw); !dynamic && base.UnknownPrice && !base.BillsCall() {
		return false
	}
	if !readableLines(raw) {
		return false
	}
	overrides, listed := raw["overrides"]
	if !listed {
		return true
	}
	steps, ok := overrides.([]any)
	if !ok {
		return false
	}
	for _, step := range steps {
		obj, ok := step.(map[string]any)
		if !ok || !readableLines(obj) {
			return false
		}
		if _, ok := stepConditions(obj); !ok {
			return false
		}
	}
	return true
}

// readableLines reports whether every known price line in raw is a number.
func readableLines(raw map[string]any) bool {
	for line := range pricingKeys {
		if v, listed := raw[line]; listed {
			if _, ok := number(v); !ok {
				return false
			}
		}
	}
	return true
}
