package agentbudget

import (
	"context"
	"math"
	"strconv"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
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

// peek reads the call's scope. Without a store there is nothing to read: a
// call that sends no budget has nothing a store could enforce.
func (p *Plugin) peek(rc *models.RequestContext, st *runState) (redisstate.AgentBudgetState, *models.APIError) {
	none := redisstate.AgentBudgetState{LimitMicros: redisstate.AgentBudgetNoLimit}
	if st.native && p.deps.Store == nil {
		return none, nativeRunUnavailable()
	}
	if p.scopes == nil {
		if st.limitMicros < 0 {
			st.skipStore = true
			return none, nil
		}
		if st.strict != nil || st.inspectRun {
			return none, p.unavailable(rc, st, errNoStore)
		}
	}
	var stored redisstate.AgentBudgetState
	var err error
	if st.strict != nil || st.inspectRun {
		stored, err = p.deps.Store.PeekStrict(context.Background(), st.org, st.scope)
		if err == nil && stored.Status == "uncertain" {
			err = redisstate.ErrAgentBudgetUnavailable
		}
	} else {
		stored, err = p.runScopes().Peek(context.Background(), st.org, st.scope)
	}
	if err != nil {
		return none, p.unavailable(rc, st, err)
	}
	return stored, nil
}

// setCap sets the call's cap from remaining (the scope's room, -1 when it
// has no limit) and its per-call terms.
func setCap(rc *models.RequestContext, st *runState, remaining int64) {
	perCall := minMicros(minMicros(usdMicros(rc.Agent.MaxCostUSD), usdMicros(rc.Agent.BudgetRemainingUSD)), st.pol.maxCallMicros)
	capMicros := minMicros(perCall, remaining)
	if capMicros < 0 {
		return
	}
	st.capMicros = capMicros
	st.capFromBudget = remaining >= 0 && (perCall < 0 || remaining <= perCall)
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
	} else if p.deps.OwnKeyPrices != nil {
		listed = p.deps.OwnKeyPrices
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

// fit admits a call under its cap: a call within it as it is, one over it
// with max_tokens clamped to fit when that leaves at least 256 tokens, and
// otherwise refuses it, naming the limit that binds: the run's budget
// (agent_budget_exhausted) or the per-call cap (agent_call_cap_exceeded). An
// unpriced model under a cap is refused with call_cap_unenforceable unless
// the org allows it.
func (p *Plugin) fit(rc *models.RequestContext, st *runState, e *estimate) *models.APIError {
	return p.fitFor(rc, st, e, modelOf(rc))
}

func (p *Plugin) fitFor(rc *models.RequestContext, st *runState, e *estimate, model string) *models.APIError {
	if st.capMicros < 0 {
		return nil
	}
	if !e.priced {
		if st.pol.allowUnpriced {
			return nil
		}
		return ErrCallCapUnenforceable(st.scope, model)
	}
	if e.micros <= st.capMicros {
		if rc.Request != nil && !hasExplicitOutputCap(rc.Request) &&
			e.card.Inclusive == nil && e.card.Completion > 0 && e.maxOut > 0 {
			setMaxTokens(rc.Request, e.maxOut)
		}
		return nil
	}
	if out, micros, ok := clampOutput(rc.Request, e, st.capMicros); ok {
		setMaxTokens(rc.Request, out)
		rc.SetResponseHeader(HeaderMaxTokensClamped, strconv.Itoa(out))
		e.micros = micros
		return nil
	}
	return e.overCap(rc, st)
}

// HoldAttempt implements pipeline.AttemptHold. When an attempt moves to another
// provider or model (such as a model fallback or failover), it re-checks the
// call's cost cap and run budget at the new target's price: lowering the output
// limit when the target still fits, or returning a refusal so the attempt is
// skipped. A retry on the same provider and model changes nothing.
func (p *Plugin) HoldAttempt(_ context.Context, rc *models.RequestContext, kind models.AttemptKind, provider, model string) *models.APIError {
	if rc == nil || rc.Flags.AdmissionDryRun != nil {
		return nil
	}
	v, ok := p.states.Load(rc)
	if !ok {
		return nil
	}
	st := v.(*runState)
	if st.native || st.strict != nil || st.done.Load() || st.capMicros < 0 {
		return nil
	}
	if provider == "" {
		provider = rc.Provider
	}
	if model == "" {
		model = modelOf(rc)
	}
	if kind == models.AttemptRetry || (provider == st.provider && model == st.model) {
		return nil
	}
	est := p.estimateFor(rc, st, provider, model)
	if apiErr := p.fitFor(rc, st, &est, model); apiErr != nil {
		return apiErr
	}
	st.provider, st.model = provider, model
	if est.micros > st.estMicros {
		st.estMicros = est.micros
	}
	if est.priced {
		st.estPriced = true
	}
	return nil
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
	probe := *rc.Request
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

// hasExplicitOutputCap reports whether the request already carries a positive
// max_tokens or max_completion_tokens limit.
func hasExplicitOutputCap(req *models.ChatCompletionRequest) bool {
	if req == nil {
		return false
	}
	return (req.MaxTokens != nil && *req.MaxTokens > 0) ||
		(req.MaxCompletionTokens != nil && *req.MaxCompletionTokens > 0)
}
