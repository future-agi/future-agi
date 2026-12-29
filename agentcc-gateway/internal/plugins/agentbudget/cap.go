package agentbudget

import (
	"cmp"
	"context"
	"math"
	"strconv"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
	"github.com/futureagi/agentcc-gateway/internal/modeldb/orgdb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Response headers the run budget sets.
const (
	HeaderBudgetRemaining  = "x-agentcc-budget-remaining-usd"
	HeaderMaxTokensClamped = "x-agentcc-max-tokens-clamped"
)

// minClampTokens is the smallest max_tokens a call over its cap is clamped
// to; below it the call is refused.
const minClampTokens = 256

// CallCap is the runBudgetCap hook (call-order step 10, before routing): a
// call in a stopped run is refused with agent_run_stopped, one whose run has
// spent its limit with agent_budget_exhausted. Otherwise it sets
// rc.Billing.CallCapUSD to the lowest of max-cost-usd, budget-remaining-usd,
// the scope's limit - spent - held and the org's
// managed_models.max_call_cost_usd, each when present, for auto routing to
// filter on and the reserve to fit the call under.
func (p *Plugin) CallCap(rc *models.RequestContext, orgCfg *tenant.OrgConfig) *models.APIError {
	if capbudget.NativeCapsRequired(rc) {
		if err := nativeRunCheck(rc); err != nil {
			return err
		}
	}
	inspectionLimit := int64(-1)
	if rc.Flags.AdmissionDryRun != nil {
		// Inspect the real policy, not a fabricated key admission. begin keeps
		// this state request-local; the ordinary cap calculation and read-only
		// scope lookup below still decide whether the probe can be admitted.
		var refusal *models.APIError
		inspectionLimit, refusal = capbudget.InspectRunLimit(orgCfg)
		if refusal != nil {
			return refusal
		}
		if inspectionLimit >= 0 && scopeOf(rc) == "" {
			return ErrCallCapUnenforceable("", modelOf(rc))
		}
	} else if capbudget.CapsEnabled(orgCfg) && !capbudget.CapRequestChecked(rc) {
		return ErrCallCapUnenforceable(scopeOf(rc), modelOf(rc))
	}
	st := p.begin(rc, orgCfg, true)
	if st == nil {
		return nil
	}
	if inspectionLimit >= 0 {
		st.inspectRun = true
		st.limitMicros = minMicros(st.limitMicros, inspectionLimit)
		st.pol.failOpen, st.pol.allowUnpriced = false, false
	}
	if st.scope == "" {
		if st.strict != nil && st.strict.RunLimit() >= 0 {
			return st.strict.RunRefusal(ErrCallCapUnenforceable("", modelOf(rc)))
		}
		setCap(rc, st, unscopedCap(rc))
		return nil
	}
	stored, apiErr := p.peek(rc, st)
	if apiErr != nil {
		return apiErr
	}
	if stored.Stopped {
		return ErrRunStopped(st.scope, stored.StopReason)
	}
	remaining := int64(-1)
	st.capRunLimit = minMicros(stored.LimitMicros, st.limitMicros)
	if limit := st.capRunLimit; limit >= 0 {
		left := limit - stored.SpentMicros
		if left < 0 || (left == 0 && st.strict == nil && !st.inspectRun) {
			return st.budgetExhausted(-1, left, limit)
		}
		remaining = max(left-stored.HeldMicros, 0)
		recordRemaining(rc, remaining)
	}
	setCap(rc, st, remaining)
	return nil
}

// unscopedCap is the budget term of a call outside any run, -1 for none: a
// call with no run id is a run of its own, so its budget-usd covers this one
// call, and is not shared with any other (on the integration line such a call is
// untouched). The per-call terms (max-cost-usd, budget-remaining-usd and the
// org's managed_models.max_call_cost_usd) apply as in a run (setCap).
func unscopedCap(rc *models.RequestContext) int64 {
	return usdMicros(rc.Agent.BudgetUSD)
}

// peek reads the call's scope, after it kept the budget that the call sends: a call
// that is refused later on has set its run's budget all the same. A dry run and a
// strict run only read. Without Redis, a call that sends no budget is held only
// when an earlier call gave its run one.
func (p *Plugin) peek(rc *models.RequestContext, st *runState) (redisstate.AgentBudgetState, *models.APIError) {
	none := redisstate.AgentBudgetState{LimitMicros: redisstate.AgentBudgetNoLimit}
	if st.native && p.deps.Store == nil {
		return none, nativeRunUnavailable()
	}
	if p.scopes == nil && (st.strict != nil || st.inspectRun) {
		if st.limitMicros < 0 {
			st.skipStore = true
			return none, nil
		}
		return none, p.unavailable(rc, st, errNoStore)
	}
	var stored redisstate.AgentBudgetState
	var err error
	if st.strict != nil || st.inspectRun {
		stored, err = p.deps.Store.PeekStrict(context.Background(), st.org, st.scope)
		if err == nil && stored.Status == "uncertain" {
			err = redisstate.ErrAgentBudgetUnavailable
		}
	} else if st.limitMicros >= 0 && rc.Flags.AdmissionDryRun == nil {
		stored, err = p.runScopes().SetLimit(context.Background(), st.org, st.scope, st.limitMicros, st.pol.scopeTTL)
	} else {
		stored, err = p.runScopes().Peek(context.Background(), st.org, st.scope)
		if stored.Open && st.limitMicros >= 0 {
			stored.LimitMicros = st.limitMicros // what the call itself would set
		}
	}
	if err != nil {
		return none, p.unavailable(rc, st, err)
	}
	return stored, nil
}

// setCap sets the call's cap from remaining (the scope's room, -1 when it
// has no limit) and its per-call terms.
func setCap(rc *models.RequestContext, st *runState, remaining int64) {
	perCall := minMicros(usdMicros(rc.Agent.MaxCostUSD), usdMicros(rc.Agent.BudgetRemainingUSD))
	st.perCallMicros, st.callerMicros = perCall, minMicros(perCall, remaining)
	capMicros := minMicros(st.callerMicros, st.pol.maxCallMicros)
	if capMicros < 0 {
		return
	}
	st.capMicros = capMicros
	st.capFromBudget = remaining >= 0 && remaining == capMicros
	usd := billing.MicrosToUSD(capMicros)
	rc.Billing.CallCapUSD = &usd
}

func usdMicros(usd *float64) int64 {
	if usd == nil {
		return -1
	}
	return billing.USDToMicros(*usd)
}

// recordRemaining puts what the scope can still hold on rc and in the
// x-agentcc-budget-remaining-usd header, floored at 0.
func recordRemaining(rc *models.RequestContext, micros int64) {
	usd := billing.MicrosToUSD(max(micros, 0))
	rc.Billing.RunBudgetRemainingUSD = &usd
	rc.SetResponseHeader(HeaderBudgetRemaining, strconv.FormatFloat(usd, 'f', 6, 64))
}

// estimate is a call's worst case and the card it was priced on.
type estimate struct {
	micros    int64
	held      int64 // what the run holds, when that is more than micros
	card      models.PriceCard
	priced    bool
	markupBps int
	maxOut    int
	// longPrompt reports that a price for long prompts raises micros.
	longPrompt bool
}

// estimate is the call's worst-case cost on the route it was given, by the credits plugin's
// estimator: billed (with the markup) for a managed call, upstream for BYOK.
// A call that is not a chat completion is held at 0 and settled at what it
// cost.
func (p *Plugin) estimate(rc *models.RequestContext, st *runState) estimate {
	return p.estimateFor(rc, st, rc.Provider, modelOf(rc))
}

func (p *Plugin) estimateFor(rc *models.RequestContext, st *runState, provider, model string) estimate {
	if capbudget.NativeCapsRequired(rc) {
		q, ok := capbudget.NativeQuoteFor(rc)
		if !ok {
			return estimate{}
		}
		n, priced := q.CapMicros()
		return estimate{micros: n, priced: priced}
	}
	req := rc.Request
	if req == nil || (rc.EndpointType != "" && rc.EndpointType != "chat") {
		return estimate{priced: true}
	}
	e := estimate{maxOut: p.defaultMaxOutFor(rc, st, provider, model)}
	listed := p.deps.Prices
	if isManaged(rc) {
		e.markupBps = p.deps.Settings.markupBps()
	} else {
		if p.deps.OwnKeyPrices != nil {
			listed = p.deps.OwnKeyPrices
		}
		if card, ok := orgOwnKeyCard(st.orgCfg, rc, provider, model, listed); ok {
			e.card = card
			if !card.Billable() {
				e.priced = true
				return e
			}
			listed = func(string, string, string) (models.PriceCard, bool) {
				return card, true
			}
		}
	}
	prices := listed
	if prices != nil {
		// The shared estimator intentionally does not pin model-lookup token
		// cards. Retain that same lookup's card for token-only clamping, without
		// a second read of a potentially refreshed price catalogue.
		prices = func(providerID, m, endpointID string) (models.PriceCard, bool) {
			card, ok := listed(providerID, m, endpointID)
			e.card = card
			return card, ok
		}
	}
	bound := admission.WorstCase(rc, provider, model, prices, e.markupBps, e.maxOut)
	e.micros, e.priced, e.longPrompt = bound.Micros, bound.Priced, bound.LongPrompt
	if bound.Card != nil {
		e.card = *bound.Card
	}
	return e
}

// defaultMaxOutFor is the output a call with no max_tokens is held for on
// (provider, model), as the credits plugin holds it.
func (p *Plugin) defaultMaxOutFor(_ *models.RequestContext, st *runState, provider, model string) int {
	configured := p.deps.Settings.ReserveDefaultOutputTokens
	if st.pol.defaultMaxTokens > 0 {
		configured = st.pol.defaultMaxTokens
	}
	modelMax := 0
	if p.deps.MaxOutput != nil {
		modelMax = p.deps.MaxOutput(provider, model)
	}
	return billing.DefaultMaxOut(modelMax, configured)
}

// fit admits a call on an own key under the org's max_call_cost_usd, by its
// estimate: a call within it as it is, one over it with max_tokens clamped to
// fit when that leaves at least 256 tokens, and otherwise refuses it
// (agent_call_cap_exceeded). An unpriced model is refused with
// call_cap_unenforceable unless the org allows it. Every other limit holds the
// most that the call can cost (CapAttempt).
func (p *Plugin) fit(rc *models.RequestContext, st *runState, e *estimate) *models.APIError {
	if st.pol.maxCallMicros < 0 || isManaged(rc) {
		return nil
	}
	return p.fitFor(rc, st, e, rc.Provider, modelOf(rc))
}

// fitFor is fit for an attempt that is sent to model at provider.
func (p *Plugin) fitFor(rc *models.RequestContext, st *runState, e *estimate, provider, model string) *models.APIError {
	capMicros := st.pol.maxCallMicros
	if !e.priced {
		if st.pol.allowUnpriced {
			return nil
		}
		return ErrCallCapUnenforceable(st.scope, model)
	}
	if e.micros <= capMicros {
		if rc.Request != nil && !hasExplicitOutputCap(rc.Request) &&
			e.card.Inclusive == nil && e.card.Completion > 0 && e.maxOut > 0 {
			sendMaxTokens(rc, e.maxOut)
		}
		return nil
	}
	if out, micros, ok := clampOutput(rc.FirstForm(provider, model), e, capMicros); ok {
		sendMaxTokens(rc, out)
		rc.SetResponseHeader(HeaderMaxTokensClamped, strconv.Itoa(out))
		e.micros = micros
		return nil
	}
	return e.explain(ErrCallCapExceeded(st.scope, e.micros, capMicros, e.lowerTokensFit(rc, capMicros)), capMicros)
}

// HoldAttempt implements pipeline.AttemptHold. It keeps each attempt of a chat
// call on an own key under the org's max_call_cost_usd, by the estimate (fitFor).
// Every other limit is kept by CapAttempt, which runs before it and takes the
// holds. An attempt that is refused leaves the call's own limits as they were. For
// one that is sent, an answer without a cost counts at what hold takes for a call
// like it, when that is more than before.
func (p *Plugin) HoldAttempt(_ context.Context, rc *models.RequestContext, kind models.AttemptKind, provider, model string) *models.APIError {
	v, ok := p.states.Load(rc)
	m := rc.Billing.Maximum
	if !ok || m == nil || m.CompareOnly || isManaged(rc) {
		return nil
	}
	st, est := v.(*runState), estimate{}
	model = cmp.Or(model, modelOf(rc))
	if kind == models.AttemptPrimary && provider == st.fitProvider && model == st.fitModel {
		return nil // fit and hold did all of this for it, and an estimate reads the whole prompt
	}
	if st.pol.maxCallMicros >= 0 || st.reserved && !m.InRun {
		est = p.estimateFor(rc, st, provider, model)
	}
	if st.pol.maxCallMicros >= 0 {
		if refusal := p.fitAttempt(rc, st, &est, kind, provider, model); refusal != nil {
			return refusal
		}
	}
	most := est.micros
	if m.InRun {
		most = m.AttemptMicros - m.ListedFees
	}
	if most > 0 {
		st.estMicros, st.estPriced = max(st.estMicros, most), true
	}
	return nil
}

// fitAttempt is fitFor for an attempt that CapAttempt has checked.
func (p *Plugin) fitAttempt(rc *models.RequestContext, st *runState, est *estimate, kind models.AttemptKind, provider, model string) *models.APIError {
	m, req := rc.Billing.Maximum, rc.Request
	before, refusal := billing.OutputCap(req, 0), p.fitFor(rc, st, est, provider, model)
	call := *m
	if refusal == nil && billing.OutputCap(req, 0) != before {
		// CapAttempt again, from the lower limit: the attempt can cost less now.
		m.MaxTokens, m.MaxCompletionTokens, m.Clamped = req.MaxTokens, req.MaxCompletionTokens, clampOf(rc)
		refusal = p.CapAttempt(rc, kind, provider, model)
		m.MaxTokens, m.MaxCompletionTokens, m.Clamped = call.MaxTokens, call.MaxCompletionTokens, call.Clamped
	}
	if refusal != nil {
		rc.SetOutputLimits(m.MaxTokens, m.MaxCompletionTokens)
		nameClamp(rc, m.Clamped)
	}
	return refusal
}

// overCap is the refusal of a call whose estimate e is over its cap.
func (e *estimate) overCap(rc *models.RequestContext, st *runState) *models.APIError {
	var refusal *models.APIError
	switch {
	case !st.capFromBudget:
		refusal = ErrCallCapExceeded(st.scope, e.micros, st.capMicros, e.lowerTokensFit(rc, st.capMicros))
	case st.scope == "":
		refusal = errCallBudgetExhausted(e.micros, st.capMicros, e.lowerTokensFit(rc, st.capMicros))
	default:
		refusal = st.budgetExhausted(e.micros, st.capMicros, st.capRunLimit)
	}
	return e.explain(refusal, st.capMicros)
}

// lowerTokensFit reports whether the call fits capMicros with one output
// token. It is true for a call that cannot be priced here.
func (e *estimate) lowerTokensFit(rc *models.RequestContext, capMicros int64) bool {
	if rc.Request == nil {
		return true
	}
	one := 1
	probe := *rc.FirstForm(rc.Provider, modelOf(rc))
	probe.MaxTokens, probe.MaxCompletionTokens = &one, nil
	card := func(string, string, string) (models.PriceCard, bool) { return e.card, true }
	least := admission.WorstCaseOf(rc, &probe, rc.Provider, modelOf(rc), card, e.markupBps, e.maxOut)
	return !least.Priced || least.Micros <= capMicros
}

// clampOutput is the largest max_tokens, at least 256 and below the call's
// own output cap, whose worst case fits capMicros, with that worst case. The
// first guess solves the estimator's formula; the estimator itself decides.
func clampOutput(req *models.ChatCompletionRequest, e *estimate, capMicros int64) (out int, micros int64, ok bool) {
	// Inclusive holds cover dimensions beyond scalar completion tokens. Never
	// clamp them with the token formula, even if the card has scalar prices.
	if req == nil || e.card.Inclusive != nil || !(e.card.Completion > 0) {
		return 0, 0, false
	}
	current := billing.OutputCap(req, e.maxOut)
	capUSD := float64(capMicros) / 1e6 * 10000 / float64(10000+max(e.markupBps, 0))
	in := float64(billing.EstimateInputTokens(req))
	guess := current - 1
	for _, card := range billing.Reachable(req)(e.card) {
		room := capUSD - in*card.Prompt - card.Request
		if g := math.Floor(room / card.DearestOutput()); g < float64(guess) {
			guess = int(g)
		}
	}
	for out = min(guess+1, current-1); out >= guess-2 && out >= minClampTokens; out-- {
		probe := *req
		probe.MaxTokens, probe.MaxCompletionTokens = &out, nil
		if micros = billing.EstimateWorstCaseMicros(&probe, e.card, e.markupBps, e.maxOut); micros <= capMicros {
			return out, micros, true
		}
	}
	return 0, 0, false
}

// setMaxTokens sets the call's output cap to n: max_completion_tokens when
// the call sent only that, else max_tokens (and both when it sent both).
func setMaxTokens(req *models.ChatCompletionRequest, n int) {
	if req == nil {
		return
	}
	v := n
	if req.MaxCompletionTokens != nil {
		req.MaxCompletionTokens = &v
		if req.MaxTokens == nil {
			return
		}
	}
	req.MaxTokens = &v
}

// sendMaxTokens is setMaxTokens for the request that is sent.
func sendMaxTokens(rc *models.RequestContext, n int) {
	if rc.Request == nil {
		return
	}
	limited := *rc.Request
	setMaxTokens(&limited, n)
	rc.SetOutputLimits(limited.MaxTokens, limited.MaxCompletionTokens)
}

// hasExplicitOutputCap reports whether the request already carries a positive
// max_tokens or max_completion_tokens limit.
func hasExplicitOutputCap(req *models.ChatCompletionRequest) bool {
	if req == nil {
		return false
	}
	return (req.MaxTokens != nil && *req.MaxTokens > 0) ||
		(req.MaxCompletionTokens != nil && *req.MaxCompletionTokens > 0)
}

// orgOwnKeyCard returns the org's own price card for a BYOK call (matching
// orgdb precedence: cost_tracking.custom_pricing while cost tracking is on,
// then model_database.overrides merged over the listed card). ok is false when
// the org sets no own price for the model.
func orgOwnKeyCard(cfg *tenant.OrgConfig, rc *models.RequestContext, provider, model string, listed models.PriceLookup) (models.PriceCard, bool) {
	if cfg == nil {
		return models.PriceCard{}, false
	}
	provider = cmp.Or(provider, rc.Provider)
	model = cmp.Or(model, modelOf(rc))
	candidates := []string{model}
	if model == modelOf(rc) && rc.Model != "" && rc.Model != model {
		candidates = append(candidates, rc.Model)
	}
	for _, m := range candidates {
		if cp := orgdb.CustomPrice(cfg, provider, m); cp != nil {
			return orgdb.CustomCard(cp), true
		}
	}
	for _, m := range candidates {
		if ov := orgdb.Override(cfg, provider, m); orgdb.HasPrice(ov) {
			var base models.PriceCard
			if listed != nil {
				base, _ = listed(provider, m, rc.Billing.EndpointID)
			}
			return orgdb.PriceCard(ov, base)
		}
	}
	return models.PriceCard{}, false
}
