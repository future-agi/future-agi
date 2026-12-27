package budget

import (
	"cmp"
	"context"
	"crypto/rand"
	"fmt"
	"strings"
	"sync"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	// orgHoldGrace is how long a hold outlives its call's deadline: the time
	// the call has to settle.
	orgHoldGrace = 30 * time.Second
	// defaultMaxCallTime bounds a call with no deadline where the server's own
	// ceiling is not set (SetMaxCallTime).
	defaultMaxCallTime = 5 * time.Minute
)

// SetDefaultHold gives the plugin budgets.default_hold_usd, what a call with a
// price but no estimate holds, at most on a route other than chat (levelHold); set
// it before the gateway serves.
func (p *Plugin) SetDefaultHold(usd float64) { p.defaultHold = usd }

// SetMaxCallTime gives the plugin server.max_request_timeout, the longest a
// call may run; set it before the gateway serves.
func (p *Plugin) SetMaxCallTime(d time.Duration) { p.maxCallTime = d }

// orgHoldTTL is how long a shared hold of the call under ctx lives when no
// release arrives: past the end of the call, or a long call would run without
// one.
func (p *Plugin) orgHoldTTL(ctx context.Context) time.Duration {
	if deadline, ok := ctx.Deadline(); ok {
		return max(time.Until(deadline), 0) + orgHoldGrace
	}
	if p.maxCallTime > 0 {
		return p.maxCallTime + orgHoldGrace
	}
	return defaultMaxCallTime + orgHoldGrace
}

// orgHold is a call's hold at one blocking level. A level is kept though it
// holds nothing (amount 0): a later attempt can cost more, or have a limit for
// its own model there (HoldAttempt).
type orgHold struct {
	counter    *orgBudgetCounter
	orgID      string
	level      string
	counted    string // the counter in the shared ledger; level names the budget
	key        string
	period     string
	limit      float64 // 0: the level limits single models only
	perModel   map[string]float64
	isProvider func(string) bool
	model      string // bookedModel of the attempt it is for
	amount     int64  // micro-dollars
	id         string // of the hold in the shared ledger
}

// modelLimit is the level's limit for the model the hold is booked under, or 0.
func (h *orgHold) modelLimit() float64 {
	limit, _ := perModelLimit(h.perModel, h.model, h.isProvider)
	return max(limit, 0)
}

// bookedModel is the model rc's spend is booked under, where the level limits
// single models; "" where it does not.
func (h *orgHold) bookedModel(rc *models.RequestContext) string {
	if len(h.perModel) == 0 {
		return ""
	}
	return bookedModel(rc, h.perModel, h.isProvider)
}

// place makes amount, booked under model, what the hold counts for in this
// replica's counter.
func (h *orgHold) place(amount int64, model string) {
	bc := h.counter
	bc.mu.Lock()
	defer bc.mu.Unlock()
	if h.amount > 0 {
		bc.heldSpend = max(bc.heldSpend-h.amount, 0)
		if h.model != "" && bc.modelHeld != nil {
			if bc.modelHeld[h.model] -= h.amount; bc.modelHeld[h.model] <= 0 {
				delete(bc.modelHeld, h.model)
			}
		}
	}
	h.amount, h.model = amount, model
	if amount > 0 {
		bc.heldSpend += amount
		if model != "" {
			if bc.modelHeld == nil {
				bc.modelHeld = make(map[string]int64)
			}
			bc.modelHeld[model] += amount
		}
	}
}

// orgBudgetReservation is what one call holds, at every blocking level it was
// checked at.
type orgBudgetReservation struct {
	durable budgetpkg.GlobalBudgetHoldBackend
	admit   bool // budgets.admission_estimate
	expires time.Time

	mu       sync.Mutex // guards what follows; taken after reserveMu
	released bool
	holds    []*orgHold
	amount   int64  // the most any attempt of the call was held for, but for one with no price
	quoted   int64  // the most an attempt with an estimate was held for
	provider string // the attempt it was last held for
	model    string
	estimate CallEstimate // of that attempt alone
}

func (r *orgBudgetReservation) Release() {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.released {
		return
	}
	r.released = true
	for _, h := range r.holds {
		model := h.model
		h.place(0, model)
		if r.durable != nil && h.id != "" {
			r.durable.ReleaseHold(h.orgID, h.counted, redisKeyPart(h.key), h.period, model, h.id)
		}
	}
}

// keepShared leaves the holds in the shared ledger to the call's settlement (Book).
func (r *orgBudgetReservation) keepShared() {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.durable = nil
}

func (p *Plugin) releaseOrgHolds(rc *models.RequestContext) {
	if v, ok := p.orgHolds.LoadAndDelete(rc); ok {
		if res, ok := v.(*orgBudgetReservation); ok {
			if rc.Billing.WaitsForCost {
				res.keepShared()
			}
			res.Release()
		}
	}
}

// unpricedSpend is what a call whose answer has no price is booked at: the
// estimate of the attempt that answered, which is the last one held, as
// attempts run one after another. With no estimate it is the most that a
// blocking level holds a call with no price at (unpricedHold), or a hard
// budget would let such calls through without end. It is 0 with no blocking
// level, for an answer with no token usage, as after a failure, and for one
// served on Future AGI credits, which charge nothing for it. It is a budget's
// own figure: no log or report shows it as the call's cost.
func (p *Plugin) unpricedSpend(rc *models.RequestContext) float64 {
	v, ok := p.orgHolds.Load(rc)
	if !ok || chatAccountingUsage(rc) == nil || servedOnCredits(rc) {
		return 0
	}
	res := v.(*orgBudgetReservation)
	res.mu.Lock()
	defer res.mu.Unlock()
	if res.estimate.State == Estimated {
		return res.estimate.USD
	}
	var booked int64
	for _, h := range res.holds {
		amount := h.amount
		if res.estimate.State == Unestimated { // it holds the default, which is a guess
			amount = unpricedHold(h.counter, h.limit, res.quoted)
		}
		booked = max(booked, amount)
	}
	return float64(booked) / 1e6
}

// unpricedHold is what a blocking level with limit holds a call with no price
// at, and what such a call is booked at, in micro-dollars: what the attempts
// before it were quoted, or the most that one call of the level has cost since
// the gateway began to count, if that is more; the whole limit when neither is
// known. Nobody can say what the call costs, so a hard budget stops soon rather
// than never. A new period keeps what is known, or its first such call would
// close the budget for every other. A level that limits single models only
// holds it at nothing.
func unpricedHold(bc *orgBudgetCounter, limit float64, quoted int64) int64 {
	if limit <= 0 {
		return 0
	}
	bc.mu.Lock()
	defer bc.mu.Unlock()
	if amount := max(quoted, bc.largest); amount > 0 {
		return amount
	}
	return models.SpendMicros(limit)
}

// unpricedOnOwnKey reports whether e is that of a call with no price that the
// org pays for itself: one on Future AGI credits costs it nothing.
func unpricedOnOwnKey(rc *models.RequestContext, e CallEstimate) bool {
	return e.State == Unpriced && rc.Metadata["billing_mode"] != models.BillingModeManaged
}

// servedOnCredits reports whether the attempt that answered rc was paid with
// Future AGI credits: the last that succeeded, else the last that was sent. The
// billing mode decides only when none is on record: a chain that mixes credits
// and the org's own keys changes it on the way, also for a model it never calls.
func servedOnCredits(rc *models.RequestContext) bool {
	paid, answered := models.CredentialType(rc.Metadata["billing_mode"]), false
	for _, a := range rc.AttemptsSnapshot() {
		if a.Outcome == models.OutcomeSuccess {
			paid, answered = a.CredentialType, true
		} else if !answered && !a.NeverSent() {
			paid = a.CredentialType
		}
	}
	// An internal key may call a managed provider with no credits involved.
	return paid == models.CredentialManaged &&
		(rc.Metadata["key_type"] != "internal" || rc.Metadata["billing_mode"] == models.BillingModeManaged)
}

// roll starts the counter's current period when a new one has begun. What is
// held stays held: a call in flight settles into the period it ends in, and
// its release takes back its own hold only. Caller must hold bc.mu.
func (bc *orgBudgetCounter) roll(period string, now time.Time) {
	start := budgetpkg.PeriodStart(period, now)
	if !start.After(bc.periodStart) {
		return
	}
	bc.totalSpend = 0
	bc.modelSpend = make(map[string]float64)
	bc.doubts = budgetpkg.Doubts{}
	bc.warnedThresholds = nil
	bc.periodStart = start
}

func (bc *orgBudgetCounter) currentHeld(period string, now time.Time) (int64, map[string]int64) {
	bc.mu.Lock()
	defer bc.mu.Unlock()

	bc.roll(period, now)
	mh := make(map[string]int64, len(bc.modelHeld))
	for m, v := range bc.modelHeld {
		mh[m] = v
	}
	return bc.heldSpend, mh
}

func (p *PricingLookup) lookupModelPricing(model string) (modelPricing, bool) {
	if p == nil || model == "" {
		return modelPricing{}, false
	}
	if mp, ok := p.pricing[model]; ok {
		return mp, true
	}
	if idx := strings.Index(model, "/"); idx >= 0 && idx+1 < len(model) {
		if mp, ok := p.pricing[model[idx+1:]]; ok {
			return mp, true
		}
	}
	if idx := strings.LastIndex(model, "/"); idx >= 0 && idx+1 < len(model) {
		if mp, ok := p.pricing[model[idx+1:]]; ok {
			return mp, true
		}
	}
	return modelPricing{}, false
}

// holdAmount is what a call holds of a blocking limit while it is in flight, in
// micro-dollars: its estimate, or the default when the call has a price but nothing to
// estimate its cost from. It is never the limit itself, which would let one
// such call at a time through. A call with no price holds nothing here: what it
// holds is each level's own (unpricedHold).
func (p *Plugin) holdAmount(e CallEstimate) int64 {
	switch e.State {
	case Estimated:
		return models.SpendMicros(e.USD)
	case Unpriced:
		return 0
	}
	return models.SpendMicros(p.defaultHold)
}

// shortCallTokens is the prompt and the answer of a short call (levelHold).
const shortCallTokens = 32

// levelHold is what a call for model holds at the level of bc, of amount, the most
// that it holds anywhere. A chat call holds all of it, and so does every call under
// budgets.admission_estimate (admit). A call on another route, such as Responses or
// Messages, holds what the dearest call of the level has cost since the gateway began
// to count, or a short call at the budget's own price for the model when that is more:
// parallel calls then share a small budget. When neither is known it holds amount.
func (p *Plugin) levelHold(rc *models.RequestContext, bc *orgBudgetCounter, model string, amount int64, admit bool) int64 {
	if admit || isChat(rc) {
		return amount
	}
	bc.mu.Lock()
	usual := bc.largest
	bc.mu.Unlock()
	if price, ok := p.pricing.lookupModelPricing(cmp.Or(model, rc.SpendModel())); ok {
		usual = max(usual, models.SpendMicros(shortCallTokens*(price.inputPerMTok+price.outputPerMTok)/1e6))
	}
	if usual <= 0 {
		return amount
	}
	return min(amount, usual)
}

// holdVerdict is a blocking limit's answer to a call.
type holdVerdict int

const (
	holdFits holdVerdict = iota
	// limitSpent: the recorded spend has reached the limit.
	limitSpent
	// overWorstCase: the call alone would pass the limit, under strict.
	overWorstCase
	// holdsFull: the calls in flight hold what the call needs.
	holdsFull
)

// judgeHold decides whether a call of amount fits a blocking limit. By
// default a call passes when nothing else is held, though amount is more than
// what is left: one call may take the spend past the limit, a burst may not.
// strict (budgets.admission_estimate) refuses that call too.
func judgeHold(limit, spent float64, held, amount int64, strict bool) holdVerdict {
	left := models.SpendMicros(limit) - models.SpendMicros(spent)
	switch {
	case left <= 0:
		return limitSpent
	case strict && amount > left:
		return overWorstCase
	case held > 0 && amount > 0 && held+amount > left:
		return holdsFull
	}
	return holdFits
}

// holdsFullRefusal is the 429 budget_throttled of a call that does not fit
// next to the calls in flight. The budget is not spent, so it asks for a
// retry: the calls in flight give back what they do not use.
func holdsFullRefusal(rc *models.RequestContext, level, key, period string, limit float64, now time.Time) *models.APIError {
	name := "org budget"
	if level != "org" {
		name = fmt.Sprintf("%s '%s' budget", level, key)
	}
	refusalPeriod := budgetpkg.RefusalPeriod(period)
	return budgetThrottled(rc, budgetpkg.RefusalLevel(level, key), refusalPeriod, budgetpkg.PeriodStart(refusalPeriod, now), tenant.BudgetActionBlock,
		fmt.Sprintf("%s: the requests in flight hold what is left of the $%s %s limit. Retry shortly.", name, usdAmount(limit), period), 1)
}

// placeOrgHolds holds what rc, estimated at e, costs at the blocking levels checked in
// checkOrgHierarchicalBudgets, in this replica and in the shared ledger. When
// another replica's holds leave no room it returns the refusal and holds
// nothing. Caller must hold hc.reserveMu.
func (p *Plugin) placeOrgHolds(ctx context.Context, rc *models.RequestContext, holds []*orgHold, e CallEstimate, admit bool, now time.Time) *models.APIError {
	if len(holds) == 0 {
		return nil
	}
	uniform, unpriced := p.holdAmount(e), unpricedOnOwnKey(rc, e)
	res := &orgBudgetReservation{admit: admit, expires: time.Now().Add(p.orgHoldTTL(ctx)),
		holds: holds, amount: uniform, provider: rc.Provider, model: e.Model, estimate: e}
	if e.State == Estimated {
		res.quoted = uniform
	}
	res.durable, _ = p.redisBudget.(budgetpkg.GlobalBudgetHoldBackend)
	for _, h := range holds {
		amount := p.levelHold(rc, h.counter, e.Model, uniform, admit)
		if unpriced {
			amount = unpricedHold(h.counter, h.limit, 0)
		}
		if amount <= 0 || (h.limit <= 0 && h.modelLimit() <= 0) {
			continue
		}
		// A call with no price must fit as a strict one: let through alone and
		// then booked at the limit, it would close the budget for every other.
		if !p.reserveShared(res, h, amount, h.model, h.limit, h.modelLimit(), unpriced || e.strict(admit)) {
			res.Release()
			if unpriced {
				return blockedMove(rc, h, unpricedMessage(h, amount), nil, now)
			}
			limit := h.limit
			if limit <= 0 {
				limit = h.modelLimit()
			}
			// Another replica may have spent the limit since it was read here;
			// the retry is then told so.
			return holdsFullRefusal(rc, h.level, h.key, h.period, limit, now)
		}
		h.place(amount, h.model)
	}
	p.orgHolds.Store(rc, res)
	rc.AddFinalizer(func() {
		p.releaseOrgHolds(rc)
	})
	return nil
}

// reserveShared makes amount, booked under model, what h holds in the shared
// ledger, and reports false when it does not fit there. A limit of 0 is not
// checked. The ledger's silence is not a refusal: the script may still have
// run, so the id is kept and the release takes back what it may hold.
func (p *Plugin) reserveShared(res *orgBudgetReservation, h *orgHold, amount int64, model string, limit, modelLimit float64, strict bool) bool {
	if res.durable == nil {
		return true
	}
	if h.id == "" {
		h.id = "obh-" + rand.Text() // no other gateway on this ledger may have it
	}
	_, allowed, ok := res.durable.ReserveHold(h.orgID, h.counted, redisKeyPart(h.key), h.period, model, h.id, float64(amount)/1e6, limit, modelLimit, time.Until(res.expires), !strict)
	return allowed || !ok
}

// HoldAttempt implements pipeline.AttemptHold. The call was admitted at the
// cost of the target it was routed to. An attempt at another one is held at
// its own cost, when that is more, and under its own model, at every level the
// call was checked at; so a move to a dearer model waits for room as a new call
// does. A retry changes nothing. Refused, the call keeps what it holds.
func (p *Plugin) HoldAttempt(ctx context.Context, rc *models.RequestContext, kind models.AttemptKind, provider, model string) *models.APIError {
	v, ok := p.orgHolds.Load(rc)
	if !ok {
		return nil
	}
	res := v.(*orgBudgetReservation)
	res.mu.Lock()
	same := res.released || (res.provider == provider && res.model == model)
	res.mu.Unlock()
	if same {
		return nil
	}
	a := Attempt{Kind: kind, Provider: provider, Model: model, FullOutput: res.admit, DenseText: res.admit}
	e := p.callEstimate(ctx, rc, a)
	if res.admit {
		if err := requireEstimate(rc, e); err != nil {
			return err
		}
	}
	uniform, unpriced := p.holdAmount(e), unpricedOnOwnKey(rc, e)

	hc := p.getOrgHierarchy(rc.Metadata[tenant.MetadataKeyOrgID])
	hc.reserveMu.Lock()
	defer hc.reserveMu.Unlock()
	res.mu.Lock()
	defer res.mu.Unlock()
	if res.released {
		return nil
	}
	if res.amount > uniform {
		uniform, e.LongPrompt = res.amount, res.estimate.LongPrompt
	}
	now := p.clock()
	type held struct {
		hold   *orgHold
		amount int64
		model  string
	}
	var moved []held
	for _, h := range res.holds {
		booked := h.bookedModel(rc)
		modelLimit, _ := perModelLimit(h.perModel, booked, h.isProvider)
		modelLimit = max(modelLimit, 0)
		amount := p.levelHold(rc, h.counter, model, uniform, res.admit)
		if unpriced {
			amount = unpricedHold(h.counter, h.limit, res.quoted)
		}
		amount = max(amount, h.amount) // a level can hold more than uniform for an attempt with no price
		if amount <= 0 || (h.limit <= 0 && modelLimit <= 0 && h.amount <= 0) || (h.amount == amount && h.model == booked) {
			continue
		}
		// What does not change was judged before.
		limit := h.limit
		if h.amount == amount {
			limit = 0
		}
		err := p.judgeMove(rc, res, h, amount, booked, limit, modelLimit, e, now)
		if err == nil && !p.reserveShared(res, h, amount, booked, limit, modelLimit, unpriced || e.strict(res.admit)) {
			err = holdsFullRefusal(rc, h.level, h.key, h.period, max(limit, modelLimit), now)
			if unpriced {
				err = blockedMove(rc, h, unpricedMessage(h, amount), nil, now)
			}
		}
		if err != nil {
			for _, m := range moved {
				if m.amount > 0 {
					p.reserveShared(res, m.hold, m.amount, m.model, 0, 0, false)
				} else if res.durable != nil {
					res.durable.ReleaseHold(m.hold.orgID, m.hold.counted, redisKeyPart(m.hold.key), m.hold.period, m.hold.model, m.hold.id)
				}
				m.hold.place(m.amount, m.model)
			}
			return err
		}
		moved = append(moved, held{h, h.amount, h.model})
		h.place(amount, booked)
	}
	res.amount, res.provider, res.model, res.estimate = uniform, provider, model, e
	if e.State == Estimated {
		res.quoted = max(res.quoted, models.SpendMicros(e.USD))
	}
	return nil
}

// judgeMove holds a move of h to amount under model to the level's limits, as
// checkLevel does a new call, leaving out what h holds already. A limit of 0
// is not checked.
func (p *Plugin) judgeMove(rc *models.RequestContext, res *orgBudgetReservation, h *orgHold, amount int64, model string, limit, modelLimit float64, e CallEstimate, now time.Time) *models.APIError {
	strict := e.strict(res.admit)
	spend, modelSpend, ledgerOK := p.getCounterSpendLedger(h.counter, h.orgID, h.counted, h.key, h.period, now)
	if res.admit && !ledgerOK {
		return ledgerUnreadableRefusal(h.level, h.key)
	}
	others, modelOthers := h.counter.currentHeld(h.period, now)
	others -= h.amount
	if h.amount > 0 && h.model != "" {
		modelOthers[h.model] = max(modelOthers[h.model]-h.amount, 0)
	}
	refusal := func(v holdVerdict, limit, spent float64, named string) *models.APIError {
		switch v {
		case holdFits:
			return nil
		case limitSpent:
			return blockedMove(rc, h, spentMessage(h.level, h.key, named, spent, limit, h.period), nil, now)
		case overWorstCase:
			msg := worstCaseMessage(h.level, h.key, float64(amount)/1e6, limit-spent)
			if named != "" {
				msg += " (" + named + " per-model budget)"
			}
			return blockedMove(rc, h, msg, &e, now)
		}
		return holdsFullRefusal(rc, h.level, h.key, h.period, limit, now)
	}
	if limit > 0 {
		if err := refusal(judgeHold(limit, spend, others, amount, strict), limit, spend, ""); err != nil {
			return err
		}
	}
	if modelLimit > 0 {
		canon := func(m string) string {
			return budgetpkg.CanonicalModelWithProviders(m, h.isProvider)
		}
		ms := canonicalModelSpend(modelSpend, canon, model)
		mh := canonicalModelHeld(modelOthers, canon, model)
		// As at admission, the model named is the one the caller asked for.
		named := "model '" + rc.Model + "'"
		if model != canon(rc.Model) {
			named += " as routed"
		}
		return refusal(judgeHold(modelLimit, ms, mh, amount, strict), modelLimit, ms, named)
	}
	return nil
}

// blockedMove is the refusal of a move that no call in flight can make room
// for, as the limit is spent or the move alone costs more than is left: the one
// a new call gets (checkLevel), which asks for no retry. onEstimate is the
// move's estimate when that is what the limit refuses, nil when it is spent.
func blockedMove(rc *models.RequestContext, h *orgHold, detail string, onEstimate *CallEstimate, now time.Time) *models.APIError {
	period := budgetpkg.RefusalPeriod(h.period)
	start := budgetpkg.PeriodStart(period, now)
	rc.Metadata["org_budget_blocked"] = "true"
	stampRefusal(rc, budgetpkg.RefusalLevel(h.level, h.key), period, start, tenant.BudgetActionBlock)
	if onEstimate != nil {
		return orgEstimateBlock(orgScope(h.level, h.key), detail, onEstimate.LongPrompt, period, start, now)
	}
	return orgBudgetBlock(orgScope(h.level, h.key), detail, period, start, now)
}

// unpricedMessage says that a call with no price, held at amount, does not fit in
// what the ledger the replicas share has left of h's limit.
func unpricedMessage(h *orgHold, amount int64) string {
	name := "org budget"
	if h.level != "org" {
		name = fmt.Sprintf("%s '%s' budget", h.level, h.key)
	}
	return fmt.Sprintf("%s: this model has no price, so its request counts as $%s, and that is more than is left of the $%s %s limit. A price for the model, in the budget settings, lets its requests be counted at their cost",
		name, usdAmount(float64(amount)/1e6), usdAmount(max(h.limit, h.modelLimit())), h.period)
}

// spentMessage says that a limit is spent: the level's, or with named the one
// it has for that model.
func spentMessage(level, key, named string, spent, limit float64, period string) string {
	of := fmt.Sprintf("spent $%s of $%s %s limit", usdAmount(spent), usdAmount(limit), period)
	switch {
	case named != "":
		return fmt.Sprintf("%s '%s' per-model budget exceeded: %s %s", level, key, named, of)
	case level != "org":
		return fmt.Sprintf("%s '%s' budget exceeded: %s", level, key, of)
	}
	return "org budget exceeded: " + of
}
