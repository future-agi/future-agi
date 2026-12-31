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
	counter         *orgBudgetCounter
	orgID           string
	level           string
	counted         string // the counter in the shared ledger; level names the budget
	key             string
	period          string
	limit           float64 // 0: the level limits single models only
	perModel        map[string]float64
	isProvider      func(string) bool
	customProviders []string
	legacyAliases   []string
	id              string // of the hold in the shared ledger

	heldAs         // what it counts for
	before *heldAs // set while the shared ledger has not settled a move from it to heldAs
	owed   bool    // the shared ledger has not answered the hold's last change (owedHolds)
}

// heldAs is what a hold counts for: an amount in micro-dollars and the model it
// is booked under (bookedModel).
type heldAs struct {
	amount int64
	model  string
}

// settled is what the hold is once nothing about it is open: heldAs, or what it
// was before a move that is not settled.
func (h *orgHold) settled() heldAs {
	if h.before != nil {
		return *h.before
	}
	return h.heldAs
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

// place makes to what the hold counts for in this replica's counter.
func (h *orgHold) place(to heldAs) { h.count(to, nil) }

// move is place while the shared ledger has not settled the change: until then
// it may have the hold as it was or as it is to be, so the model it was booked
// under keeps its share too. to is never less than what the hold counts for.
func (h *orgHold) move(to heldAs) {
	before := h.settled()
	h.count(to, &before)
}

func (h *orgHold) count(to heldAs, before *heldAs) {
	bc := h.counter
	bc.mu.Lock()
	defer bc.mu.Unlock()
	h.tally(-1)
	h.heldAs, h.before = to, before
	h.tally(1)
}

// tally adds the hold to its counter, or with sign -1 takes it out. Caller must
// hold h.counter.mu.
func (h *orgHold) tally(sign int64) {
	bc := h.counter
	bc.heldSpend = max(bc.heldSpend+sign*h.amount, 0)
	bc.addModelHeld(h.model, sign*h.amount)
	if h.before != nil && h.before.model != h.model {
		bc.addModelHeld(h.before.model, sign*h.before.amount)
	}
}

// addModelHeld adds amount to what is held for model. Caller must hold bc.mu.
func (bc *orgBudgetCounter) addModelHeld(model string, amount int64) {
	if model == "" || amount == 0 {
		return
	}
	if bc.modelHeld == nil {
		bc.modelHeld = make(map[string]int64)
	}
	if bc.modelHeld[model] += amount; bc.modelHeld[model] <= 0 {
		delete(bc.modelHeld, model)
	}
}

// orgBudgetReservation is what one call holds, at every blocking level it was
// checked at.
type orgBudgetReservation struct {
	durable budgetpkg.GlobalBudgetHoldBackend
	admit   bool // budgets.admission_estimate
	expires time.Time
	owes    *owedHolds

	mu       sync.Mutex // guards what follows and the holds; taken before reserveMu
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
		h.place(heldAs{model: h.model})
		h.owed = !r.tellShared(h, h.heldAs)
	}
	r.owes.add(r)
}

// tellShared makes to what h holds in the shared ledger, without a check, and
// reports whether the ledger answered. Caller must hold r.mu.
func (r *orgBudgetReservation) tellShared(h *orgHold, to heldAs) bool {
	if r.durable == nil || h.id == "" {
		return true
	}
	if to.amount <= 0 {
		return r.durable.ReleaseHold(h.orgID, h.counted, redisKeyPart(h.key), h.period, to.model, h.id)
	}
	_, _, ok := r.durable.ReserveHold(h.orgID, h.counted, redisKeyPart(h.key), h.period, to.model, h.id, float64(to.amount)/1e6, 0, 0, time.Until(r.expires), true)
	return ok
}

// settleOwed tells the shared ledger again what it has not answered, and returns
// the first hold it still does not answer for. Caller must hold r.mu.
func (r *orgBudgetReservation) settleOwed() *orgHold {
	var silent *orgHold
	for _, h := range r.holds {
		if !h.owed {
			continue
		}
		to := h.settled()
		if r.tellShared(h, to) {
			h.owed = false
			h.place(to)
		} else if silent == nil {
			silent = h
		}
	}
	return silent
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
		amount := h.settled().amount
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
	bc.unpricedBooked = false
	bc.doubts = budgetpkg.Doubts{}
	bc.warnedThresholds = nil
	bc.periodStart = start
}

func (bc *orgBudgetCounter) markUnpricedBooked(period string, now time.Time) {
	if bc == nil {
		return
	}
	bc.mu.Lock()
	defer bc.mu.Unlock()
	bc.roll(period, now)
	bc.unpricedBooked = true
}

func (bc *orgBudgetCounter) hasUnpricedBooked(period string, now time.Time) bool {
	if bc == nil {
		return false
	}
	bc.mu.Lock()
	defer bc.mu.Unlock()
	bc.roll(period, now)
	return bc.unpricedBooked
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
// checkOrgHierarchicalBudgets, in this replica alone (shareOrgHolds does the
// rest). Caller must hold hc.reserveMu.
func (p *Plugin) placeOrgHolds(ctx context.Context, rc *models.RequestContext, holds []*orgHold, e CallEstimate, admit bool) *orgBudgetReservation {
	uniform, unpriced := p.holdAmount(e), unpricedOnOwnKey(rc, e)
	res := &orgBudgetReservation{admit: admit, expires: time.Now().Add(p.orgHoldTTL(ctx)), owes: &p.owedHolds,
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
		h.place(heldAs{amount, h.model})
	}
	return res
}

// shareOrgHolds places the holds of res, held in this replica already, in the
// shared ledger, which checks them against every replica's spend and holds. When
// they leave no room it returns the refusal and rc holds nothing: what the
// ledger does not answer the release of is told again (owedHolds). It waits for
// Redis, so the caller must not hold hc.reserveMu.
func (p *Plugin) shareOrgHolds(rc *models.RequestContext, res *orgBudgetReservation, now time.Time) *models.APIError {
	unpriced := unpricedOnOwnKey(rc, res.estimate)
	// A call with no price must fit as a strict one: let through alone and
	// then booked at the limit, it would close the budget for every other.
	strict := unpriced || res.estimate.strict(res.admit)
	for _, h := range res.holds {
		amount := h.amount
		if amount <= 0 {
			continue
		}
		allowed, ledgerOK := p.reserveShared(res, h, amount, h.model, h.limit, h.modelLimit(), strict, h.legacyAliases)
		if !ledgerOK && res.admit {
			res.Release()
			return ledgerUnreadableRefusal(h.level, h.key)
		}
		if ledgerOK && !allowed {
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
	}
	p.orgHolds.Store(rc, res)
	rc.AddFinalizer(func() {
		p.releaseOrgHolds(rc)
	})
	return nil
}

// reserveShared makes amount, booked under model, what h holds in the shared
// ledger. It reports whether the hold fit and whether the ledger answered. A
// limit of 0 is not checked. The hold id is always kept on h so release cleans
// up any hold that may have been written before a timeout.
func (p *Plugin) reserveShared(res *orgBudgetReservation, h *orgHold, amount int64, model string, limit, modelLimit float64, strict bool, modelAliases []string) (allowed, ok bool) {
	if res.durable == nil {
		return true, true
	}
	if h.id == "" {
		h.id = "obh-" + rand.Text() // no other gateway on this ledger may have it
	}
	var aliases []string
	if model != "" && modelLimit > 0 {
		aliases = modelAliases
	}
	_, allowed, ok = res.durable.ReserveHold(h.orgID, h.counted, redisKeyPart(h.key), h.period, model, h.id, float64(amount)/1e6, limit, modelLimit, time.Until(res.expires), !strict, aliases...)
	return allowed, ok
}

// holdMove is what an attempt at another target makes of one level's hold.
type holdMove struct {
	*orgHold
	to         heldAs
	limit      float64 // the limits the move is checked against; 0 where it changes nothing
	modelLimit float64
	aliases    []string
	ledger     budgetpkg.SpendReading
}

// HoldAttempt implements pipeline.AttemptHold. The call was admitted at the
// cost of the target it was routed to. An attempt at another one is held at
// its own cost, when that is more, and under its own model, at every level the
// call was checked at; so a move to a dearer model waits for room as a new call
// does. A retry changes nothing. Refused, the call keeps what it holds. It
// waits for Redis before and after hc.reserveMu, never under it.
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

	// Held to the end, also while Redis is asked: a release in the middle would
	// miss a hold that is only being placed. Nothing but this call waits for it.
	res.mu.Lock()
	defer res.mu.Unlock()
	if res.released {
		return nil
	}
	if h := res.settleOwed(); h != nil && res.admit {
		return ledgerUnreadableRefusal(h.level, h.key)
	}
	if res.amount > uniform {
		uniform, e.LongPrompt = res.amount, res.estimate.LongPrompt
	}
	now := p.clock()
	moves := p.holdMoves(rc, res, model, uniform, unpriced)
	p.readMoves(moves)
	if err := p.moveLocally(rc, res, moves, e, now); err != nil {
		return err
	}
	if err := p.shareMoves(rc, res, moves, e, now); err != nil {
		return err
	}
	res.amount, res.provider, res.model, res.estimate = uniform, provider, model, e
	if e.State == Estimated {
		res.quoted = max(res.quoted, models.SpendMicros(e.USD))
	}
	return nil
}

// holdMoves lists the holds of res that change when rc's next attempt, at model, is
// held at uniform or the level's part of it (levelHold). Caller must hold res.mu.
func (p *Plugin) holdMoves(rc *models.RequestContext, res *orgBudgetReservation, model string, uniform int64, unpriced bool) []*holdMove {
	var moves []*holdMove
	for _, h := range res.holds {
		amount := p.levelHold(rc, h.counter, model, uniform, res.admit)
		m := &holdMove{orgHold: h, to: heldAs{amount, h.bookedModel(rc)}, limit: h.limit}
		modelLimit, _ := perModelLimit(h.perModel, m.to.model, h.isProvider)
		m.modelLimit = max(modelLimit, 0)
		if unpriced {
			m.to.amount = unpricedHold(h.counter, h.limit, res.quoted)
		}
		m.to.amount = max(m.to.amount, h.amount) // a level can hold more than uniform for an attempt with no price
		if m.to.amount <= 0 || (h.limit <= 0 && m.modelLimit <= 0 && h.amount <= 0) || (m.to == h.heldAs && h.before == nil) {
			continue
		}
		if h.amount == m.to.amount && h.before == nil { // what does not change was judged before
			m.limit = 0
		}
		moves = append(moves, m)
	}
	return moves
}

// readMoves is readLedger for the levels of moves.
func (p *Plugin) readMoves(moves []*holdMove) {
	if len(moves) == 0 || p.redisBudget == nil || !p.redisBudget.Available() {
		return
	}
	levels := make([]budgetpkg.SpendLevel, len(moves))
	for i, m := range moves {
		levels[i] = budgetpkg.SpendLevel{Level: m.counted, Key: redisKeyPart(m.key), Period: m.period}
	}
	for i, reading := range p.redisBudget.GetSpends(moves[0].orgID, levels) {
		moves[i].ledger = reading
	}
}

// moveLocally judges every move and makes it in this replica, as one step among
// the org's calls. A move that is refused leaves every hold as it was. Caller
// must hold res.mu.
func (p *Plugin) moveLocally(rc *models.RequestContext, res *orgBudgetReservation, moves []*holdMove, e CallEstimate, now time.Time) *models.APIError {
	hc := p.getOrgHierarchy(rc.Metadata[tenant.MetadataKeyOrgID])
	hc.reserveMu.Lock()
	defer hc.reserveMu.Unlock()
	type undo struct {
		now    heldAs
		before *heldAs
	}
	var done []undo
	for _, m := range moves {
		if err := p.judgeMove(rc, res, m, e, now); err != nil {
			for j, u := range done {
				moves[j].count(u.now, u.before)
			}
			return err
		}
		done = append(done, undo{m.heldAs, m.before})
		m.move(m.to)
	}
	return nil
}

// shareMoves makes the moves, made in this replica already, in the shared ledger,
// which checks them against every replica's spend and holds. When one is refused
// the ledger is told what every hold was before; until it answers, this replica
// counts the dearer hold too (owedHolds). Caller must hold res.mu.
func (p *Plugin) shareMoves(rc *models.RequestContext, res *orgBudgetReservation, moves []*holdMove, e CallEstimate, now time.Time) *models.APIError {
	unpriced := unpricedOnOwnKey(rc, e)
	for i, m := range moves {
		allowed, ledgerOK := p.reserveShared(res, m.orgHold, m.to.amount, m.to.model, m.limit, m.modelLimit, unpriced || e.strict(res.admit), m.aliases)
		var err *models.APIError
		if !ledgerOK && res.admit {
			err = ledgerUnreadableRefusal(m.level, m.key)
		} else if ledgerOK && !allowed {
			err = holdsFullRefusal(rc, m.level, m.key, m.period, max(m.limit, m.modelLimit), now)
			if unpriced {
				err = blockedMove(rc, m.orgHold, unpricedMessage(m.orgHold, m.to.amount), nil, now)
			}
		}
		if err == nil {
			continue
		}
		for j, back := range moves {
			// A refused move left the ledger as it was; one without an answer may not have.
			if j < i || (j == i && !ledgerOK) {
				if back.owed = !res.tellShared(back.orgHold, back.settled()); back.owed {
					continue
				}
			}
			back.place(back.settled())
		}
		res.owes.add(res)
		return err
	}
	for _, m := range moves {
		m.owed = false
		m.place(m.to)
	}
	return nil
}

// judgeMove holds m to the level's limits, as checkLevel does a new call, leaving
// out what the hold counts for already. Caller must hold hc.reserveMu.
func (p *Plugin) judgeMove(rc *models.RequestContext, res *orgBudgetReservation, m *holdMove, e CallEstimate, now time.Time) *models.APIError {
	h, amount, model, limit, modelLimit := m.orgHold, m.to.amount, m.to.model, m.limit, m.modelLimit
	strict := e.strict(res.admit)
	// Held before spent, as in checkLevel.
	others, modelOthers := h.counter.currentHeld(h.period, now)
	spend, modelSpend, ledgerOK := p.mergeLedger(h.counter, m.ledger, h.period, now)
	if res.admit && !ledgerOK {
		return ledgerUnreadableRefusal(h.level, h.key)
	}
	others -= h.amount
	if h.model != "" {
		modelOthers[h.model] = max(modelOthers[h.model]-h.amount, 0)
	}
	if h.before != nil && h.before.model != h.model {
		modelOthers[h.before.model] = max(modelOthers[h.before.model]-h.before.amount, 0)
	}
	refusal := func(v holdVerdict, limit, spent float64, named string) *models.APIError {
		switch v {
		case holdFits:
			return nil
		case limitSpent:
			msg := spentMessage(h.level, h.key, named, spent, limit, h.period) +
				unpricedSpentNote(unpricedOnOwnKey(rc, e), h.counter.hasUnpricedBooked(h.period, now))
			return blockedMove(rc, h, msg, nil, now)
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
		ms := canonicalModelSpend(modelSpend, model, h.isProvider)
		mh := canonicalModelHeld(modelOthers, model, h.isProvider)
		// As at admission, the model named is the one the caller asked for.
		named := "model '" + rc.Model + "'"
		if model != budgetpkg.CanonicalModelWithProviders(rc.Model, h.isProvider) {
			named += " as routed"
		}
		if err := refusal(judgeHold(modelLimit, ms, mh, amount, strict), modelLimit, ms, named); err != nil {
			return err
		}
		if res.durable != nil {
			m.aliases = legacyModelAliases(model, h.customProviders, modelSpend, h.isProvider, rc.Model, rc.RoutedModel, rc.FallbackModel)
		}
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

// unpricedSpentNote appends an explanation when a spent blocking limit refuses
// a call for a model with no price, or when unpriced calls booked conservative
// spend into that counter in the current period.
func unpricedSpentNote(callUnpriced, counterHasUnpriced bool) string {
	switch {
	case callUnpriced && counterHasUnpriced:
		return "; this model has no price, and unpriced calls were counted conservatively against this budget (at the highest prior call or the full limit). Set a price for the model in Org config > Budgets > Custom pricing to count future calls at actual cost"
	case callUnpriced:
		return "; this model has no price, so blocking budgets count each call conservatively (at the highest prior call or the full limit). Set a price for the model in Org config > Budgets > Custom pricing to count future calls at actual cost"
	case counterHasUnpriced:
		return "; this total includes conservative spend counted for calls to models without a price. Set prices for unpriced models in Org config > Budgets > Custom pricing to count future calls at actual cost"
	default:
		return ""
	}
}
