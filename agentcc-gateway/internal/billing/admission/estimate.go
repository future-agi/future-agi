// Package admission computes a hop's worst-case hold without mutating the
// request or ledger. Credits and the spend guard must use the same estimate
// (credits may then hold for a larger output limit that it also sends, and for
// the most the call can cost at that limit: CreditBound).
package admission

import (
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/inclusive"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Estimate carries the estimate and the bookkeeping only credits may apply.
// Card is the selected reserve card, not a write to rc.Billing.ReservePrice.
// Unpriced distinguishes a missing model price from a refused admission shape.
// UnansweredMicros is billing.UnansweredMicros, or the same for an inclusive
// card; nil when Micros is the charge. Once credits hold for a larger output
// limit or for the most the call can cost, only Micros is raised.
// LongPrompt reports that a price for long prompts raises Micros, for the text
// of a refusal.
type Estimate struct {
	Micros           int64
	UnansweredMicros *int64
	Priced           bool
	Card             *models.PriceCard
	Inclusive        bool
	Unpriced         bool
	LongPrompt       bool
	FeeMicros        int64 // the part of CreditBound for searches and for reading files
}

// WorstCase estimates the exact hop using its pinned inclusive card, its
// endpoint set, its pinned token card, or its model price, in that order.
// Token-only endpoint selection, arithmetic and rounding remain billing's
// existing HighestCard/EstimateWorstCaseMicros path.
func WorstCase(rc *models.RequestContext, providerID, model string, prices models.PriceLookup, markupBps, defaultMaxOut int) Estimate {
	return WorstCaseOf(rc, rc.FirstForm(providerID, model), providerID, model, prices, markupBps, defaultMaxOut)
}

// WorstCaseOf is WorstCase for req in place of rc.Request: the chat shape of a
// request that reaches its provider in another format, whose rc.Request is nil.
func WorstCaseOf(rc *models.RequestContext, req *models.ChatCompletionRequest, providerID, model string, prices models.PriceLookup, markupBps, defaultMaxOut int) Estimate {
	if req == nil && rc.EndpointType == "decision" && rc.DecisionRequest != nil {
		return decisionWorstCase(rc, providerID, model, prices, markupBps, defaultMaxOut)
	}
	if card := rc.Billing.ReservePrice; card != nil && card.Inclusive != nil {
		return inclusiveEstimate(rc, req, model, card)
	}
	if set := rc.Billing.EndpointSet; len(set) > 0 {
		hasInclusive := false
		for _, ref := range set {
			hasInclusive = hasInclusive || ref.Price.Inclusive != nil
		}
		if !hasInclusive {
			card, micros, ok := billing.HighestCard(set, req, markupBps, defaultMaxOut)
			if !ok {
				return Estimate{}
			}
			e := Estimate{Micros: micros, Priced: true, Card: &card,
				UnansweredMicros: billing.UnansweredMicros(set, req, micros, markupBps, defaultMaxOut)}
			e.LongPrompt = e.raised() && billing.LongPrompt(req, card, micros, markupBps, defaultMaxOut)
			return e
		}
		var best Estimate
		var owed int64
		for i, ref := range set {
			e := cardEstimate(rc, req, model, &ref.Price, markupBps, defaultMaxOut)
			if !e.Priced {
				return Estimate{}
			}
			if e.UnansweredMicros == nil {
				owed = max(owed, e.Micros)
			} else {
				owed = max(owed, *e.UnansweredMicros)
			}
			if i == 0 || e.Micros > best.Micros {
				best = e
			}
		}
		if best.UnansweredMicros = nil; owed < best.Micros {
			best.UnansweredMicros = &owed
		}
		best.LongPrompt = best.LongPrompt && best.raised()
		return best
	}
	if card := rc.Billing.ReservePrice; card != nil {
		return cardEstimate(rc, req, model, card, markupBps, defaultMaxOut)
	}
	if prices != nil {
		if card, ok := prices(providerID, model, rc.Billing.EndpointID); ok && card.Billable() {
			e := cardEstimate(rc, req, model, &card, markupBps, defaultMaxOut)
			if card.Inclusive == nil {
				// The old model-lookup token path did not pin a reserve card.
				e.Card = nil
			}
			return e
		}
	}
	return Estimate{Unpriced: true}
}

func cardEstimate(rc *models.RequestContext, req *models.ChatCompletionRequest, model string, card *models.PriceCard, markupBps, defaultMaxOut int) Estimate {
	if card.Inclusive != nil {
		return inclusiveEstimate(rc, req, model, card)
	}
	micros := billing.EstimateWorstCaseMicros(req, *card, markupBps, defaultMaxOut)
	e := Estimate{Micros: micros, Priced: card.Billable(), Card: card,
		UnansweredMicros: billing.UnansweredMicros([]models.EndpointRef{{Price: *card}}, req, micros, markupBps, defaultMaxOut)}
	e.LongPrompt = e.raised() && billing.LongPrompt(req, *card, micros, markupBps, defaultMaxOut)
	return e
}

// raised reports whether more than the base text prices is in Micros. It spares
// most calls the second count of their prompt in billing.LongPrompt.
func (e Estimate) raised() bool { return e.UnansweredMicros != nil && *e.UnansweredMicros < e.Micros }

// decisionInputOverheadTokens adds a conservative framing buffer on top of the
// raw JSON body byte length so a managed decision hold is never $0 and covers
// tokenization overhead for small payloads.
const decisionInputOverheadTokens = 256

func decisionWorstCase(rc *models.RequestContext, providerID, model string, prices models.PriceLookup, markupBps, defaultMaxOut int) Estimate {
	inTokens := len(rc.DecisionRequest.Body) + decisionInputOverheadTokens
	outTokens := max(defaultMaxOut, 0)
	priceCard := func(card models.PriceCard) (int64, bool) {
		if !card.Billable() {
			return 0, false
		}
		if card.ExplicitFree {
			return 0, true
		}
		usd := 0.0
		for _, c := range card.Reachable(func() int { return inTokens }) {
			usd = max(usd, float64(inTokens)*c.Prompt+float64(outTokens)*c.DearestOutput()+c.Request)
		}
		micros := billing.WithMarkup(usd, markupBps)
		if micros <= 0 && (card.Prompt > 0 || card.Completion > 0 || card.Request > 0) {
			micros = 1
		}
		return micros, true
	}
	if set := rc.Billing.EndpointSet; len(set) > 0 {
		var bestCard models.PriceCard
		var bestMicros int64
		for i, ref := range set {
			m, ok := priceCard(ref.Price)
			if !ok {
				return Estimate{}
			}
			if i == 0 || m > bestMicros {
				bestCard, bestMicros = ref.Price, m
			}
		}
		return Estimate{Micros: bestMicros, Priced: true, Card: &bestCard}
	}
	if card := rc.Billing.ReservePrice; card != nil {
		m, ok := priceCard(*card)
		if !ok {
			return Estimate{}
		}
		return Estimate{Micros: m, Priced: true, Card: card}
	}
	if prices != nil {
		if card, ok := prices(providerID, model, rc.Billing.EndpointID); ok && card.Billable() {
			m, priced := priceCard(card)
			if !priced {
				return Estimate{}
			}
			return Estimate{Micros: m, Priced: true}
		}
	}
	return Estimate{Unpriced: true}
}

func inclusiveEstimate(rc *models.RequestContext, req *models.ChatCompletionRequest, model string, card *models.PriceCard) Estimate {
	e := Estimate{Card: card, Inclusive: true}
	if req == nil {
		return e
	}
	hop := *req
	hop.Model = model
	hop.Extra = map[string]json.RawMessage{}
	for k, v := range req.Extra {
		hop.Extra[k] = append(json.RawMessage(nil), v...)
	}
	if injected := rc.Metadata["upstream_provider_object"]; injected != "" && rc.Billing.UpstreamUser != "" {
		if string(hop.Extra["provider"]) == injected {
			delete(hop.Extra, "provider")
		}
		if string(hop.Extra["usage"]) == `{"include":true}` {
			delete(hop.Extra, "usage")
		}
	}
	// Before credits captures the caller extensions, the guard must treat the
	// current request as that capture. Later hops retain the original capture,
	// even when a token hop stripped or overwrote those caller extensions.
	original := rc.Billing.AdmissionExtra
	if !rc.Billing.AdmissionCaptured {
		original = req.Extra
	}
	for k, v := range original {
		hop.Extra[k] = append(json.RawMessage(nil), v...)
	}
	micros, err := inclusive.Bound(&hop, card.Inclusive)
	e.Micros, e.Priced = micros, err == nil
	// As billing.UnansweredMicros: the quote without its steps and image output.
	if base := *card.Inclusive; e.Priced && (base.StepInput != "" || base.ImageOutRate != "") {
		base.StepInput, base.ImageOutRate = "", ""
		if owed, err := inclusive.Bound(&hop, &base); err == nil && owed < micros {
			e.UnansweredMicros = &owed
		}
	}
	if e.raised() && card.Inclusive.StepInput != "" {
		short := *card.Inclusive
		short.StepInput = ""
		least, err := inclusive.Bound(&hop, &short)
		e.LongPrompt = err == nil && least < micros
	}
	return e
}
