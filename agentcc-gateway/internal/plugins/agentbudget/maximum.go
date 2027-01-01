package agentbudget

import (
	"context"
	"fmt"
	"math"
	"math/bits"
	"sort"
	"strconv"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
	"github.com/futureagi/agentcc-gateway/internal/billing/mediabound"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// mostOutputTokens is the highest limit that is priced and sent under a maximum,
// far above any answer. A caller can send any number, and the price of a much
// larger one does not fit an int64: billing.WithMarkup then gives a lower price.
const mostOutputTokens = math.MaxInt32

// ModelFacts is what the gateway knows about the model that an attempt on credits is
// sent to.
type ModelFacts struct {
	ID                 string // with its maker, such as openai/gpt-5.5
	Context, MaxOutput int    // 0 when unknown
	// KeepsLimit says that an answer ends at the output limit that is sent.
	// RefusesLongPrompts says that a prompt above Context is not served.
	KeepsLimit, RefusesLongPrompts bool
	NoFiles                        bool // a PDF is read for a fee
	Search                         mediabound.Search
}

// UseModelFacts sets Deps.Facts, for the server that is made after the plugin.
func (p *Plugin) UseModelFacts(facts func(rc *models.RequestContext, providerID, model string) ModelFacts) {
	p.deps.Facts = facts
}

// setMaximum records the limits that every attempt of the call keeps
// (CapAttempt), and applies them to the first one.
func (p *Plugin) setMaximum(rc *models.RequestContext, st *runState, est *estimate) *models.APIError {
	req := rc.Request
	if req == nil || (st.callerMicros < 0 && st.pol.maxCallMicros < 0) || (rc.EndpointType != "" && rc.EndpointType != "chat") {
		return nil
	}
	configured := p.deps.Settings.ReserveDefaultOutputTokens
	if st.pol.defaultMaxTokens > 0 {
		configured = st.pol.defaultMaxTokens
	}
	m := &models.CallMaximum{Micros: st.callerMicros, CreditsMicros: st.pol.maxCallMicros, Scope: st.scope,
		FromBudget: st.callerMicros >= 0 && st.callerMicros != st.perCallMicros, InRun: st.capRunLimit >= 0, RunHeld: -1,
		PerCall: rc.Agent.MaxCostUSD != nil || (st.scope == "" && rc.Agent.BudgetUSD != nil), AllowUnpriced: st.pol.allowUnpriced, CompareOnly: st.strict != nil,
		MaxTokens: req.MaxTokens, MaxCompletionTokens: req.MaxCompletionTokens, DefaultOutput: configured,
		Clamped: clampOf(rc)} // by fit
	rc.Billing.Maximum = m
	if refusal := p.CapAttempt(rc, models.AttemptPrimary, rc.Provider, modelOf(rc)); refusal != nil {
		if st.strict != nil && refusal.Code == CodeBudgetExhausted && st.strict.RunLimit() == st.capRunLimit {
			refusal = st.strict.RunRefusal(refusal)
		}
		return est.explain(refusal, st.capMicros)
	}
	priced := st.strict == nil && m.CostOf != nil
	// A priced credit call needs none: in a run both amounts are set below, without a store nothing is held.
	if st.strict == nil && !(priced && isManaged(rc) && (m.InRun || st.skipStore)) {
		*est = p.estimate(rc, st) // at the limit that is sent
	}
	if m.InRun {
		est.held = m.AttemptMicros
		if priced {
			// The estimate knows neither the limit that credits send nor an own price.
			est.micros, est.priced = est.held, true
		}
	}
	return nil
}

// CapAttempt keeps the next attempt of a call under the call's maximum: with
// what the earlier attempts can have cost, it may cost no more. An attempt on
// credits counts at the most that it can cost, and one on an own key at its
// estimate (capOwnKey). It lowers the attempt's output limit until that fits, and
// refuses it when less than minClampTokens would be left. It takes no hold, and
// it starts from the caller's own limits, so it can run twice for one attempt
// and a cheap model does not keep the low limit of a dear one. Only a further
// attempt in a run that needs more than the call holds there takes a hold.
func (p *Plugin) CapAttempt(rc *models.RequestContext, kind models.AttemptKind, providerID, model string) *models.APIError {
	m := rc.Billing.Maximum
	if m == nil || rc.Request == nil {
		return nil
	}
	spent := spent(rc)
	refusal := p.capTo(rc, kind, providerID, model, m.Micros, spent)
	// A strict call has one attempt, which its hold was taken for.
	if refusal != nil || m.RunHeld < 0 || m.CompareOnly || spent+m.AttemptMicros <= m.RunHeld {
		return refusal
	}
	return p.holdMore(rc, kind, providerID, model, spent)
}

// holdMore gives a further attempt its own hold on the run, for what the call's
// earlier holds do not cover. A run with less room lowers the attempt, and one
// with too little refuses it.
func (p *Plugin) holdMore(rc *models.RequestContext, kind models.AttemptKind, providerID, model string, spent int64) *models.APIError {
	m, ctx := rc.Billing.Maximum, context.Background()
	v, ok := p.states.Load(rc)
	if !ok {
		return ErrBudgetExhausted(m.Scope, m.AttemptMicros, 0)
	}
	st := v.(*runState)
	run, err := p.runScopes().Peek(ctx, st.org, st.scope)
	if err != nil {
		return p.unavailable(rc, st, err)
	}
	lower := func(room int64) *models.APIError {
		m.FromBudget = true // the refusal names the run
		defer func() { m.FromBudget = false }()
		return p.capTo(rc, kind, providerID, model, room, spent)
	}
	if left := m.RunHeld + max(run.RemainingMicros(), 0); spent+m.AttemptMicros > left {
		if refusal := lower(left); refusal != nil {
			return refusal
		}
	}
	more, id := spent+m.AttemptMicros-m.RunHeld, fmt.Sprintf("%s:%d", st.holdID, len(st.moreHolds)+1)
	if more <= 0 {
		return nil
	}
	_, refusal, err := p.runScopes().Reserve(ctx, st.org, st.scope, id, more, ScopeOptions{LimitMicros: st.limitMicros, TTL: st.pol.scopeTTL})
	if err != nil {
		return p.unavailable(rc, st, err)
	}
	if refusal == nil {
		st.moreHolds, m.RunHeld = append(st.moreHolds, id), m.RunHeld+more
	} else if refusal.Code == CodeBudgetExhausted {
		return lower(m.RunHeld) // another call took the room since: send what the call's own holds pay for
	}
	return refusal
}

// capTo is CapAttempt for a limit of the caller or the run (-1 for none) and what
// the earlier attempts can have cost.
func (p *Plugin) capTo(rc *models.RequestContext, kind models.AttemptKind, providerID, model string, limit, spent int64) *models.APIError {
	m, req, b := rc.Billing.Maximum, rc.Request, &rc.Billing
	managed := isManaged(rc)
	b.OutputCeiling, m.AttemptMicros, m.CostOf = 0, 0, nil
	if !m.CompareOnly {
		rc.SetOutputLimits(m.MaxTokens, m.MaxCompletionTokens)
	}
	sent := billing.OutputCap(req, 0)
	creditsLimit := managed && sent == 0 // credits choose the limit, and name it in the header
	if !creditsLimit {
		nameClamp(rc, m.Clamped)
	}
	orgLimit := false
	if managed && m.CreditsMicros >= 0 && (limit < 0 || m.CreditsMicros < limit) {
		limit, orgLimit = m.CreditsMicros, true
	}
	if limit < 0 && m.RunHeld < 0 {
		return nil
	}
	room := int64(math.MaxInt64)
	if limit >= 0 {
		room = max(limit-spent, 0)
	}
	if !managed {
		return p.capOwnKey(rc, kind, providerID, model, room)
	}

	hop, priced := p.hop(rc, providerID, model)
	if !priced {
		if m.AllowUnpriced {
			return nil
		}
		return ErrCallCapUnenforceable(m.Scope, model)
	}
	facts := ModelFacts{ID: model}
	if p.deps.Facts != nil {
		facts = p.deps.Facts(rc, providerID, model)
	}
	hop.Search = facts.Search
	if hop.Search.Guessed && !m.PerCall && m.CreditsMicros < 0 {
		hop.Search = mediabound.Search{} // counts in the run after the call, as the fee of a tool does
	}
	m.CostOf = hop.UsageCost
	// 0 or below is no limit, also beside one: a provider can read only that field.
	old, current := aboveZero(req.MaxTokens), aboveZero(req.MaxCompletionTokens)
	noLimit := sent == 0 || old != req.MaxTokens || current != req.MaxCompletionTokens
	if !m.CompareOnly {
		rc.SetOutputLimits(old, current)
	}
	out := sent
	if noLimit && m.CompareOnly {
		facts.KeepsLimit = false
	} else if out == 0 {
		out = billing.DefaultMaxOut(facts.MaxOutput, m.DefaultOutput)
		if !m.InRun && facts.MaxOutput > 0 {
			out = facts.MaxOutput
		}
	}
	out = min(out, mostOutputTokens)
	first := rc.FirstForm(providerID, model)
	worst := func(output int) admission.Estimate {
		at := *first
		if sent > 0 {
			setMaxTokens(&at, output)
		}
		return admission.WorstCaseOf(rc, &at, providerID, model, func(string, string, string) (models.PriceCard, bool) { return hop.Cards[0], true }, hop.MarkupBps, output)
	}
	est := worst(out)
	if !est.Priced {
		return ErrCallCapUnenforceable(m.Scope, model)
	}
	if est.Inclusive {
		if m.AttemptMicros = est.Micros; est.Micros > room {
			one := estimate{card: hop.Cards[0], markupBps: hop.MarkupBps, maxOut: out}
			return maximumRefusal(m, est.Micros, room, orgLimit, one.lowerTokensFit(rc, room))
		}
		return nil
	}
	top, high := out, est.Micros
	if !facts.KeepsLimit && facts.MaxOutput > out {
		top = facts.MaxOutput
		high = worst(top).Micros
	}
	atLeast := straightLine(worst(1).Micros, high, top) // more than the bound for a prompt above the context
	hop.Row, hop.Context = mediabound.ModelRow{ID: facts.ID, NoFiles: facts.NoFiles}, facts.Context
	if facts.NoFiles { // only the fee needs the pages
		hop.Pages = admission.CountPDFs(b)
	}
	if facts.RefusesLongPrompts {
		hop.Row.ContextLength = facts.Context
	}
	bound, fees, ok := admission.SureBound(first, hop)
	if !ok && hop.Search.Guessed {
		refusal := errCallCapUnknown(m.Scope, model, unknownSearches)
		if !m.PerCall {
			refusal.Message += orgSetsCap
		}
		return refusal
	} else if !ok {
		return errCallCapUnknown(m.Scope, model, "context length")
	}
	hop.Reading = fees.Reading
	m.CostOf = hop.UsageCost
	paysOutput := bound(1e6) > bound(0)
	if paysOutput && (out <= 0 && facts.KeepsLimit || facts.MaxOutput <= 0 && !facts.KeepsLimit) {
		return errCallCapUnknown(m.Scope, model, "maximum output")
	}
	cost := func(output int) int64 { return max(bound(output), atLeast(output)) }
	if !facts.KeepsLimit {
		longest := cost(max(out, facts.MaxOutput))
		cost = func(int) int64 { return longest }
	}
	most, want := cost(out), out
	if most > room {
		if facts.KeepsLimit && !m.CompareOnly && out > minClampTokens {
			fits := sort.Search(out-minClampTokens, func(i int) bool { return cost(minClampTokens+i) > room })
			out = minClampTokens + fits - 1
		}
		if out == want || out < minClampTokens {
			refusal := maximumRefusal(m, most, room, orgLimit, facts.KeepsLimit && cost(1) <= room)
			if !facts.KeepsLimit && paysOutput {
				refusal.Message += fmt.Sprintf(" For this model we count the longest answer it can write (%d tokens), because we cannot be sure that max_tokens is kept.",
					max(want, facts.MaxOutput))
			}
			hop.Pages = admission.CountPDFs(b)
			refusal.Message += uncountedText(admission.UncountedPDFs(req, hop))
			return refusal
		}
		most = cost(out)
	}
	m.AttemptMicros = most
	switch {
	case m.CompareOnly || !paysOutput:
	case creditsLimit:
		if facts.KeepsLimit && out < facts.MaxOutput { // else the longest answer fits: credits do as without a maximum
			b.OutputCeiling = out
		}
		if b.OutputCeiling > 0 && b.OutputLimit > out { // a retry on the hold of the attempt before it
			b.OutputLimit = out
			rc.SetResponseHeader(HeaderMaxTokensClamped, strconv.Itoa(out))
		}
	case out != sent:
		sendMaxTokens(rc, out)
		if out < want {
			rc.SetResponseHeader(HeaderMaxTokensClamped, strconv.Itoa(out))
		}
	}
	return nil
}

// capOwnKey is capTo for an attempt on an own key, with room left of the call's
// limits. It counts the attempt at its estimate, the prompt and the output limit at the
// price per token, as the org's max_call_cost_usd does (fitFor): the provider bills the
// org for its own key, so the limit is no promise of ours. The org's own price for the
// model can count here when it is the lower one (ownKeyEstimate); fitFor always reads it.
// An output limit is sent only when the caller's, or the default of a call with none,
// has to be lowered.
func (p *Plugin) capOwnKey(rc *models.RequestContext, kind models.AttemptKind, providerID, model string, room int64) *models.APIError {
	m := rc.Billing.Maximum
	if m.CompareOnly {
		return nil // its quote was compared with every limit (ProcessRequest)
	}
	if req := rc.Request; billing.OutputCap(req, 0) > 0 { // a field of 0 or below beside a limit is not sent, as on credits
		rc.SetOutputLimits(aboveZero(req.MaxTokens), aboveZero(req.MaxCompletionTokens))
	}
	e := p.ownKeyEstimate(rc, kind, providerID, model)
	if !e.priced {
		if m.AllowUnpriced {
			return nil
		}
		return ErrCallCapUnenforceable(m.Scope, model)
	}
	if e.micros > room {
		out, micros, ok := clampOutput(rc.FirstForm(providerID, model), &e, room)
		if !ok {
			return maximumRefusal(m, e.micros, room, false, e.lowerTokensFit(rc, room))
		}
		sendMaxTokens(rc, out)
		rc.SetResponseHeader(HeaderMaxTokensClamped, strconv.Itoa(out))
		e.micros = micros
	}
	m.AttemptMicros = e.micros
	return nil
}

// ownKeyEstimate is the estimate of an attempt on an own key: at the listed price, or at
// the price that the attempt is recorded at when that gives less, or when the list has none.
func (p *Plugin) ownKeyEstimate(rc *models.RequestContext, kind models.AttemptKind, providerID, model string) estimate {
	m := rc.Billing.Maximum
	e := p.estimateAt(rc, providerID, model, p.ownKeyList(), 0, m.DefaultOutput)
	if e.priced {
		m.CostOf = admission.Hop{Cards: []models.PriceCard{e.card}}.UsageCost
	}
	if p.deps.OwnKeyHop == nil {
		return e
	}
	// A model with a price per image can cost more than its tokens, and the call
	// is then recorded without a price.
	hop, ok := p.deps.OwnKeyHop(rc, kind, providerID, model)
	if !ok || !hop.Cards[0].Billable() || e.card.Image != 0 {
		return e
	}
	m.CostOf = hop.UsageCost
	own := p.estimateAt(rc, providerID, model, func(string, string, string) (models.PriceCard, bool) { return hop.Cards[0], true }, 0, m.DefaultOutput)
	if own.priced && (!e.priced || own.micros < e.micros) {
		return own
	}
	return e
}

// clampOf is the lowered output limit that the answer's header names, "" for none.
func clampOf(rc *models.RequestContext) string {
	for _, header := range rc.ResponseHeaders() {
		if header.Name == HeaderMaxTokensClamped {
			return header.Value
		}
	}
	return ""
}

// nameClamp puts limit in that header, "" for no header.
func nameClamp(rc *models.RequestContext, limit string) {
	rc.DeleteResponseHeader(HeaderMaxTokensClamped)
	if limit != "" {
		rc.SetResponseHeader(HeaderMaxTokensClamped, limit)
	}
}

// aboveZero is limit, or nil when it is 0 or below.
func aboveZero(limit *int) *int {
	if limit != nil && *limit <= 0 {
		return nil
	}
	return limit
}

// straightLine is the estimate of a call at an output limit of 1 to top, from its
// values at both ends: each estimate counts the whole prompt, and a search needs
// many. An estimate is the dearest of its price cards, and the price of a card is
// a straight line, so between the ends it is never above the line through them.
func straightLine(low, high int64, top int) func(output int) int64 {
	rise, steps := uint64(max(high-low, 0)), uint64(max(top-1, 1))
	return func(output int) int64 {
		// In 128 bits: a caller can send any limit.
		hi, lo := bits.Mul64(rise, min(uint64(max(output-1, 0)), steps))
		part, rest := bits.Div64(hi, lo, steps)
		if rest > 0 {
			part++
		}
		return low + int64(part)
	}
}

// spent is what the call's finished attempts can still be charged at: their
// reported usage at the price of their check, and the most that one without an answer could
// cost. One that ended with a status of the provider costs nothing.
func spent(rc *models.RequestContext) int64 {
	var micros int64
	for _, a := range rc.AttemptsSnapshot() {
		switch {
		case a.Usage != nil && !a.UsageEstimated && a.Pricing != nil && a.Pricing.CostOf != nil:
			micros += a.Pricing.CostOf(a.Usage)
		case a.Unanswered || a.Billable:
			micros += a.MostMicros()
		}
	}
	return min(micros, math.MaxInt64/2)
}

// hop is the price of an attempt on credits; ok is false when there is none.
func (p *Plugin) hop(rc *models.RequestContext, providerID, model string) (admission.Hop, bool) {
	cards := admission.HopCards(rc, providerID, model, p.deps.Prices)
	for _, card := range cards {
		if !card.Billable() {
			return admission.Hop{}, false
		}
	}
	return admission.Hop{Cards: cards, MarkupBps: p.deps.Settings.markupBps()}, len(cards) > 0
}
