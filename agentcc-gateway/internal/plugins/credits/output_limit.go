package credits

import (
	"context"
	"encoding/json"
	"log/slog"
	"math"
	"net/http"
	"slices"
	"strconv"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
	"github.com/futureagi/agentcc-gateway/internal/billing/mediabound"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
)

const (
	// middleOutputTokens is the limit tried between
	// managed.default_max_output_tokens and
	// managed.reserve_default_output_tokens when the balance is too small for
	// the first, and the largest one beside a part whose size is only guessed
	// (hasUnsizedPart), unless the caller's thinking budget needs more.
	middleOutputTokens = 16_384
	// balanceShare is the part of the free balance (one in balanceShare) one
	// call's larger default may hold, so calls that run at the same time are
	// not refused for it.
	balanceShare = 4
	// inputMargin widens the prompt estimate (billing.EstimateDenseInputTokens)
	// where the context must fit the prompt and the limit: a provider refuses a
	// limit that does not fit.
	// Counted in December 2026 for 28 message texts with the tokenizers of
	// GPT-4, GPT-4o, Llama 3, Qwen, DeepSeek, Gemma 3 and Mistral: at most 1.06
	// times the estimate for prose, 1.45 times for numbers, JSON, hex and emoji.
	// Not covered: single digits with spaces between them (1.54 times), random
	// letters and digits (up to 2.57 times), and a prompt that is mostly tool
	// definitions, whose JSON can count up to 1.96 times its own tokens. For
	// Claude 1.5 is an assumption: it has no public tokenizer.
	inputMargin = 1.5
	// leastOutputTokens is the lowest limit that a maximum price sends
	// (agentbudget minClampTokens).
	leastOutputTokens = 256
)

// holdOutput holds a request that sets no output limit for the largest one its
// org's free balance allows, and records that limit for the dispatch to send
// (rc.Billing.OutputLimit): what the provider may produce is what was held.
// The lowest limit needs only its own hold. It is base, or a request whose
// thinking budget is above that limit is held at base when it does not fit: the
// larger limits refuse no call that base admits. A request that gets no limit
// from the gateway (outputLimits) is held at base.
//
// These holds are estimates, and they choose the limit. The hold that is taken
// is the bound of the call at that limit when it fits (holdBound).
func (p *Plugin) holdOutput(rc *models.RequestContext, providerID, model string, base admission.Estimate, mode billing.ReserveMode) (*models.APIError, error) {
	clearOutputLimit(rc)
	keepBilledHold(rc)
	row := mediabound.ModelRow{ID: model, ContextLength: rc.Billing.EndpointContext, NoFiles: p.noFiles != nil && p.noFiles(providerID, model)}
	if p.contextLength != nil {
		row.ContextLength = max(row.ContextLength, p.contextLength(providerID, model))
	}
	bound := admission.CreditBound(rc, providerID, row, p.prices, p.settings.markupBps())
	limits, room, full := p.outputLimits(rc, providerID, model)
	// The call's maximum price sets a ceiling. The balance picks a limit as for any
	// other call, and the ceiling lowers it. One limit is always sent: without it
	// the answer has no end that the maximum could pay for.
	ceiling := rc.Billing.OutputCeiling
	if ceiling > 0 && rc.Request != nil && rc.Request.MaxTokens == nil && rc.Request.MaxCompletionTokens == nil {
		limits = slices.DeleteFunc(limits, func(n int) bool { return n == 0 || n > room })
		if len(limits) == 0 {
			limits = []int{min(ceiling, max(room, leastOutputTokens))} // beside a long prompt
		}
		room, full = math.MaxInt, max(full, ceiling)
	} else {
		ceiling = math.MaxInt
	}
	if len(limits) == 0 {
		refused, err := p.holdBound(rc, model, base, bound, p.largestOutput(rc, providerID, model, row.ContextLength), mode)
		if err == nil && refused == nil && base.OutputLimit > 0 {
			rc.Billing.OutputLimit = base.OutputLimit
		}
		return refused, err
	}
	// A call with no answer costs what base charges for one: a larger limit
	// raises the hold, not that charge.
	owed := base.Micros
	if base.UnansweredMicros != nil {
		owed = *base.UnansweredMicros
	}
	var free int64
	if len(limits) > 1 {
		acct, err := p.orgLedger.Account(context.Background(), orgIDOf(rc))
		if err != nil {
			slog.Error("managed credits: reading the balance failed; refusing the managed request",
				"request_id", rc.RequestID, "org_id", orgIDOf(rc), "error", err)
			return nil, err
		}
		free = acct.AvailableMicros() + rc.Billing.HoldExcessMicros
	}
	for i, limit := range limits {
		if limit == 0 {
			break
		}
		last := i == len(limits)-1
		lowest := last || limits[i+1] == 0
		est := admission.WorstCase(rc, providerID, model, p.prices, p.settings.markupBps(), limit)
		if !lowest && est.Micros > free/balanceShare {
			continue
		}
		if limit > room {
			break // the balance allows more than the context does
		}
		if limit > ceiling {
			limit = ceiling
			est = admission.WorstCase(rc, providerID, model, p.prices, p.settings.markupBps(), limit)
		}
		est.UnansweredMicros = &owed
		refused, err := p.holdBound(rc, model, est, bound, limit, mode)
		if err != nil || (refused != nil && last) {
			return refused, err
		}
		if refused != nil {
			continue
		}
		if est.Card != nil {
			rc.Billing.ReservePrice = est.Card
		}
		rc.Billing.OutputLimit = limit
		if limit < full {
			rc.SetResponseHeader(agentbudget.HeaderMaxTokensClamped, strconv.Itoa(limit))
		}
		return nil, nil
	}
	return p.holdBound(rc, model, base, bound, p.largestOutput(rc, providerID, model, row.ContextLength), mode)
}

// holdBound holds the most that the call can cost with an answer of output
// tokens (admission.CreditBound), or est when the balance is too small for
// that: no call that est admits is refused for its bound. Such an uncovered call
// waits only for another one of its org. An owned request keeps est, because its
// ledger charges the whole hold for a call without an answer.
func (p *Plugin) holdBound(rc *models.RequestContext, model string, est admission.Estimate, raised func(admission.Estimate, int) admission.Estimate, output int, mode billing.ReserveMode) (*models.APIError, error) {
	if rc.Billing.OwnedRequired || rc.Billing.OwnedRequest {
		return p.hold(rc, model, est, est.Micros, mode)
	}
	bound := raised(est, output)
	rc.Billing.FeeMicros = bound.FeeMicros
	if bound.Micros <= est.Micros {
		return p.hold(rc, model, est, est.Micros, mode)
	}
	refused, err := p.hold(rc, model, bound, bound.Micros, mode)
	if err == nil && refused == nil {
		rc.Billing.AttemptExcessMicros = bound.Micros - est.Micros
		rc.Billing.HoldExcessMicros += rc.Billing.AttemptExcessMicros
	}
	if err != nil || refused == nil || refused.Status != http.StatusPaymentRequired {
		return refused, err
	}
	uncovered := billing.ReserveNewUncovered
	if mode == billing.ReserveAdd {
		uncovered = billing.ReserveAddUncovered
	}
	refused, err = p.hold(rc, model, est, bound.Micros, uncovered)
	if err == nil && refused == nil && rc.Billing.CreditsRemainingMicros != nil {
		slog.Info("managed credits: the balance does not cover the most this call can cost",
			"request_id", rc.RequestID, "model", model, "bound_micros", bound.Micros, "hold_micros", est.Micros,
			"free_micros", *rc.Billing.CreditsRemainingMicros+est.Micros)
	}
	return refused, err
}

// keepBilledHold leaves the last hold whole when an attempt reported usage on it:
// that attempt can be billed for more than its estimate.
func keepBilledHold(rc *models.RequestContext) {
	b, n := &rc.Billing, rc.UsageAttemptCount()
	if n > b.UsageAttempts {
		b.HoldExcessMicros -= b.AttemptExcessMicros
	}
	b.UsageAttempts, b.AttemptExcessMicros = n, 0
}

// largestOutput is the most a call without a limit can produce: the model's
// maximum, else its context, else what its estimate assumes.
func (p *Plugin) largestOutput(rc *models.RequestContext, providerID, model string, context int) int {
	most := rc.Billing.EndpointMaxOutput
	if p.maxOutput != nil {
		most = max(most, p.maxOutput(providerID, model))
	}
	if most <= 0 {
		most = context
	}
	if most <= 0 {
		most = p.defaultMaxOut(rc, providerID, model)
	}
	return most
}

// clearOutputLimit forgets the limit an earlier attempt was held for, and its
// header: with a limit from the gateway no other plugin has set one.
func clearOutputLimit(rc *models.RequestContext) {
	if rc.Billing.OutputLimit > 0 {
		rc.DeleteResponseHeader(agentbudget.HeaderMaxTokensClamped)
	}
	rc.Billing.OutputLimit = 0
}

// outputLimits is the limits a request may be held for and sent with, the
// largest first, or nil when the gateway sends none and the hold is as large
// as managed.reserve_default_output_tokens makes it: the caller set a limit;
// the request is not a chat; managed.default_max_output_tokens is 0; the
// request is on the owned ledger, which has no test with these limits; the
// model is listed as free; the prompt leaves no room for the smallest one; or
// the caller's thinking budget is not below any of them. The last entry is 0, a
// hold without a limit, when only the smallest one is too small for that budget.
//
// Every limit is at most the model's maximum and the lowest maximum of the
// endpoints the call is pinned to. room is what the prompt leaves of the
// context. A larger limit becomes room when room is at least 16,384 tokens or
// the model's maximum; below that it would cut answers that a caller with
// enough credits gets today, so it stays above room and is not sent. A smaller
// balance still gets the limits that fit into room.
//
// A model without a known maximum gets only the smallest one: a provider refuses
// a limit above its maximum.
//
// An org's default_max_tokens_estimate is the only limit when it is set. full
// is the limit without that estimate, the balance and an unsized part; a lower
// one is named in the response header.
func (p *Plugin) outputLimits(rc *models.RequestContext, providerID, model string) (limits []int, room, full int) {
	req, b := rc.FirstForm(providerID, model), &rc.Billing
	if req == nil || req.MaxTokens != nil || req.MaxCompletionTokens != nil || p.settings.DefaultMaxOutputTokens <= 0 ||
		(b.ReservePrice != nil && b.ReservePrice.Inclusive != nil) ||
		p.listedFree(rc, providerID, model) {
		return nil, math.MaxInt, 0
	}
	most := math.MaxInt
	if p.maxOutput != nil {
		if n := p.maxOutput(providerID, model); n > 0 {
			most = n
		}
	}
	if b.EndpointMaxOutput > 0 {
		most = min(most, b.EndpointMaxOutput)
	}
	room = math.MaxInt
	window := b.EndpointContext
	if window <= 0 && p.contextLength != nil {
		window = p.contextLength(providerID, model)
	}
	if window > 0 {
		room = window - int(inputMargin*float64(billing.EstimateDenseInputTokens(req)))
	}
	full = min(p.settings.DefaultMaxOutputTokens, most, room)
	want := []int{p.settings.DefaultMaxOutputTokens, middleOutputTokens, p.settings.ReserveDefaultOutputTokens}
	if n := p.orgEstimate(rc); n > 0 {
		want = []int{n}
	}
	if most == math.MaxInt {
		want = []int{min(want[len(want)-1], p.settings.ReserveDefaultOutputTokens)}
		if _, logged := p.unknownMax.LoadOrStore(providerID+"/"+model, true); !logged {
			slog.Warn("managed credits: a model has no known maximum output; calls without a limit get the smallest one",
				"provider", providerID, "model", model, "output_limit", want[0])
		}
	}
	least := min(want[len(want)-1], most)
	thinking := thinkingBudget(req)
	roomLimits := room >= min(middleOutputTokens, most)
	if least > room && !roomLimits {
		return nil, room, 0
	}
	if hasUnsizedPart(req) && thinking < middleOutputTokens {
		most = min(most, middleOutputTokens)
	}
	for _, n := range want {
		if n = min(n, most); roomLimits {
			n = min(n, room)
		}
		if n > thinking && (len(limits) == 0 || n < limits[len(limits)-1]) {
			limits = append(limits, n)
		}
	}
	if len(limits) > 0 && least <= thinking {
		limits = append(limits, 0)
	}
	return limits, room, full
}

// hasUnsizedPart reports whether a message carries a document, audio or video,
// also inside an image_url part.
// The prompt estimate only guesses their size, so the context may have less
// room than it seems.
func hasUnsizedPart(req *models.ChatCompletionRequest) bool {
	for _, m := range req.Messages {
		for _, part := range m.ParsedContent().Parts {
			if kind := mediabound.Kind(part); kind != "" && kind != "image" {
				return true
			}
		}
	}
	return false
}

// listedFree reports whether the card the hold is taken at is the catalogue's
// for a free model. A card that only lacks a token price is not.
func (p *Plugin) listedFree(rc *models.RequestContext, providerID, model string) bool {
	if card := rc.Billing.ReservePrice; card != nil {
		return card.ExplicitFree
	}
	if p.prices == nil {
		return false
	}
	card, ok := p.prices(providerID, model, rc.Billing.EndpointID)
	return ok && card.ExplicitFree
}

// orgEstimate is the org's default_max_tokens_estimate, 0 when unset.
func (p *Plugin) orgEstimate(rc *models.RequestContext) int {
	if p.orgMaxTokens == nil {
		return 0
	}
	return max(p.orgMaxTokens(orgIDOf(rc)), 0)
}

// thinkingBudget is the caller's reasoning.max_tokens, 0 when unset. A
// provider refuses an output limit that is not above it.
func thinkingBudget(req *models.ChatCompletionRequest) int {
	var reasoning struct {
		MaxTokens int `json:"max_tokens"`
	}
	if json.Unmarshal(req.Extra["reasoning"], &reasoning) != nil {
		return 0
	}
	return reasoning.MaxTokens
}
