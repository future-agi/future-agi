// Package admission computes a hop's worst-case hold without mutating the
// request or ledger. Credits and the spend guard must use the same estimate
// (credits may then hold for a larger output limit that it also sends, and for
// the most the call can cost at that limit: CreditBound).
package admission

import (
	"encoding/json"
	"math"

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
	OutputLimit      int   // reserved output token ceiling enforced on native /v1/responses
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
	if req == nil {
		switch rc.EndpointType {
		case "decision":
			if rc.DecisionRequest != nil {
				return decisionWorstCase(rc, providerID, model, prices, markupBps, defaultMaxOut)
			}
		case "embedding":
			if rc.EmbeddingRequest != nil {
				return embeddingWorstCase(rc, providerID, model, prices, markupBps)
			}
		case "image":
			if rc.ImageRequest != nil {
				return imageWorstCase(rc, providerID, model, prices, markupBps)
			}
		case "speech", "speech_stream":
			if rc.SpeechRequest != nil {
				return speechWorstCase(rc, providerID, model, prices, markupBps)
			}
		case "transcription", "translation":
			if rc.TranscriptionReq != nil || rc.TranslationReq != nil {
				return audioWorstCase(rc, providerID, model, prices, markupBps, defaultMaxOut)
			}
		case "rerank":
			if rc.RerankRequest != nil {
				return rerankWorstCase(rc, providerID, model, prices, markupBps)
			}
		case "responses":
			if rc.ResponsesBodyLen > 0 || rc.PassThrough != nil {
				return responsesWorstCase(rc, providerID, model, prices, markupBps, defaultMaxOut)
			}
		}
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

func estimateWithCard(rc *models.RequestContext, providerID, model string, prices models.PriceLookup, priceCard func(models.PriceCard) (int64, bool)) Estimate {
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
		if card, ok := prices(providerID, model, rc.Billing.EndpointID); ok {
			m, priced := priceCard(card)
			if !priced {
				return Estimate{}
			}
			c := card
			return Estimate{Micros: m, Priced: true, Card: &c}
		}
	}
	return Estimate{Unpriced: true}
}

func decisionWorstCase(rc *models.RequestContext, providerID, model string, prices models.PriceLookup, markupBps, defaultMaxOut int) Estimate {
	inTokens := len(rc.DecisionRequest.Body) + decisionInputOverheadTokens
	outTokens := max(defaultMaxOut, 0)
	return estimateWithCard(rc, providerID, model, prices, func(card models.PriceCard) (int64, bool) {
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
	})
}

const (
	embeddingInputOverheadTokens = 64
	imageTokenOutputPerImage     = 8192
	audioCompressedBytesPerSec   = 500.0
	audioTokensPerSecUpper       = 50.0
	audioOutputTokensPerSecUpper = 10.0
	rerankDocsPerSearchUnit      = 100
)

func embeddingInputUpperBound(raw json.RawMessage) int {
	var single string
	if json.Unmarshal(raw, &single) == nil {
		return len(single) + embeddingInputOverheadTokens
	}
	var texts []string
	if json.Unmarshal(raw, &texts) == nil {
		total := embeddingInputOverheadTokens
		for _, s := range texts {
			total += len(s) + 8
		}
		return total
	}
	var ids []int
	if json.Unmarshal(raw, &ids) == nil {
		return len(ids) + embeddingInputOverheadTokens
	}
	var nested [][]int
	if json.Unmarshal(raw, &nested) == nil {
		total := embeddingInputOverheadTokens
		for _, seq := range nested {
			total += len(seq) + 8
		}
		return total
	}
	return len(raw) + embeddingInputOverheadTokens
}

func embeddingWorstCase(rc *models.RequestContext, providerID, model string, prices models.PriceLookup, markupBps int) Estimate {
	inTokens := embeddingInputUpperBound(rc.EmbeddingRequest.Input)
	return estimateWithCard(rc, providerID, model, prices, func(card models.PriceCard) (int64, bool) {
		if !card.BillableForEndpoint("embedding") {
			return 0, false
		}
		if card.ExplicitFree {
			return 0, true
		}
		usd := 0.0
		for _, c := range card.Reachable(func() int { return inTokens }) {
			usd = max(usd, float64(inTokens)*c.Prompt+c.Request)
		}
		micros := billing.WithMarkup(usd, markupBps)
		if micros <= 0 && (card.Prompt > 0 || card.Request > 0) {
			micros = 1
		}
		return micros, true
	})
}

func imageWorstCase(rc *models.RequestContext, providerID, model string, prices models.PriceLookup, markupBps int) Estimate {
	n := 1
	if rc.ImageRequest.N != nil && *rc.ImageRequest.N > 1 {
		n = *rc.ImageRequest.N
	}
	inTokens := len(rc.ImageRequest.Prompt) + 128
	outTokens := n * imageTokenOutputPerImage
	return estimateWithCard(rc, providerID, model, prices, func(card models.PriceCard) (int64, bool) {
		if !card.BillableForEndpoint("image") {
			return 0, false
		}
		if card.ExplicitFree {
			return 0, true
		}
		var usd float64
		switch {
		case card.Image > 0:
			usd = float64(n)*card.Image + card.Request
		case card.Prompt > 0 || card.Completion > 0:
			for _, c := range card.Reachable(func() int { return inTokens }) {
				usd = max(usd, float64(inTokens)*c.Prompt+float64(outTokens)*c.DearestOutput()+c.Request)
			}
		case card.Request > 0:
			usd = card.Request
		default:
			return 0, false
		}
		micros := billing.WithMarkup(usd, markupBps)
		if micros <= 0 && usd > 0 {
			micros = 1
		}
		return micros, true
	})
}

func speechWorstCase(rc *models.RequestContext, providerID, model string, prices models.PriceLookup, markupBps int) Estimate {
	chars := max(1, rc.SpeechRequest.Characters())
	return estimateWithCard(rc, providerID, model, prices, func(card models.PriceCard) (int64, bool) {
		if !card.BillableForEndpoint(rc.EndpointType) {
			return 0, false
		}
		if card.ExplicitFree {
			return 0, true
		}
		var usd float64
		switch {
		case card.Prompt > 0 && card.Completion == 0:
			usd = float64(chars)*card.Prompt + card.Request
		case card.Request > 0:
			usd = card.Request
		default:
			return 0, false
		}
		micros := billing.WithMarkup(usd, markupBps)
		if micros <= 0 && usd > 0 {
			micros = 1
		}
		return micros, true
	})
}

func audioWorstCase(rc *models.RequestContext, providerID, model string, prices models.PriceLookup, markupBps, defaultMaxOut int) Estimate {
	var fileData []byte
	var prompt string
	if rc.TranscriptionReq != nil {
		fileData = rc.TranscriptionReq.FileData
		prompt = rc.TranscriptionReq.Prompt
	} else if rc.TranslationReq != nil {
		fileData = rc.TranslationReq.FileData
		prompt = rc.TranslationReq.Prompt
	}
	var estSecs float64
	if secs, ok := models.WAVDurationSeconds(fileData); ok && secs > 0 {
		estSecs = max(1.0, math.Ceil(secs))
	} else {
		estSecs = max(1.0, math.Ceil(float64(len(fileData))/audioCompressedBytesPerSec))
	}
	inTokens := int(math.Ceil(estSecs*audioTokensPerSecUpper)) + len(prompt) + decisionInputOverheadTokens
	outTokens := max(defaultMaxOut, int(math.Ceil(estSecs*audioOutputTokensPerSecUpper))+decisionInputOverheadTokens)
	return estimateWithCard(rc, providerID, model, prices, func(card models.PriceCard) (int64, bool) {
		if !card.BillableForEndpoint(rc.EndpointType) {
			return 0, false
		}
		if card.ExplicitFree {
			return 0, true
		}
		var usd float64
		switch {
		case card.Audio > 0:
			usd = estSecs*card.Audio + card.Request
		case card.Prompt > 0 && card.Completion > 0:
			for _, c := range card.Reachable(func() int { return inTokens }) {
				usd = max(usd, float64(inTokens)*c.Prompt+float64(outTokens)*c.DearestOutput()+c.Request)
			}
		case card.Request > 0:
			usd = card.Request
		default:
			return 0, false
		}
		micros := billing.WithMarkup(usd, markupBps)
		if micros <= 0 && usd > 0 {
			micros = 1
		}
		return micros, true
	})
}

func rerankWorstCase(rc *models.RequestContext, providerID, model string, prices models.PriceLookup, markupBps int) Estimate {
	req := rc.RerankRequest
	units := 1
	if len(req.Documents) > rerankDocsPerSearchUnit {
		units = (len(req.Documents) + rerankDocsPerSearchUnit - 1) / rerankDocsPerSearchUnit
	}
	inTokens := len(req.Query) + embeddingInputOverheadTokens
	for _, doc := range req.Documents {
		inTokens += len(doc) + 8
	}
	return estimateWithCard(rc, providerID, model, prices, func(card models.PriceCard) (int64, bool) {
		if !card.BillableForEndpoint("rerank") {
			return 0, false
		}
		if card.ExplicitFree {
			return 0, true
		}
		var usd float64
		switch {
		case card.Request > 0:
			usd = float64(units) * card.Request
		case card.Prompt > 0 && card.Completion == 0:
			for _, c := range card.Reachable(func() int { return inTokens }) {
				usd = max(usd, float64(inTokens)*c.Prompt+c.Request)
			}
		default:
			return 0, false
		}
		micros := billing.WithMarkup(usd, markupBps)
		if micros <= 0 && usd > 0 {
			micros = 1
		}
		return micros, true
	})
}

func responsesWorstCase(rc *models.RequestContext, providerID, model string, prices models.PriceLookup, markupBps, defaultMaxOut int) Estimate {
	inTokens := rc.ResponsesBodyLen + decisionInputOverheadTokens
	outTokens := rc.ResponsesMaxOutputTokens
	if outTokens <= 0 {
		outTokens = max(defaultMaxOut, 0)
	}
	est := estimateWithCard(rc, providerID, model, prices, func(card models.PriceCard) (int64, bool) {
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
	})
	if est.Priced && outTokens > 0 && (est.Card == nil || !est.Card.ExplicitFree) {
		est.OutputLimit = outTokens
	}
	return est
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
