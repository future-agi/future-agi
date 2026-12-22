package budget

import (
	"context"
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

type orgPendingHold struct {
	counter    *orgBudgetCounter
	orgID      string
	level      string
	key        string
	period     string
	model      string
	amount     float64
	limit      float64
	modelLimit float64
	// admitLone is the default rule on the shared ledger: with nothing else
	// held, a call passes though its amount is more than what is left.
	admitLone bool
}

type orgHeldLevel struct {
	counter    *orgBudgetCounter
	orgID      string
	level      string
	key        string
	durableKey string
	period     string
	model      string
	amount     float64
	holdID     string
}

type orgBudgetReservation struct {
	once    sync.Once
	durable budgetpkg.GlobalBudgetHoldBackend
	holds   []orgHeldLevel
}

func (r *orgBudgetReservation) Release() {
	if r == nil {
		return
	}
	r.once.Do(func() {
		for _, h := range r.holds {
			h.counter.mu.Lock()
			h.counter.heldSpend -= h.amount
			if h.counter.heldSpend < 0 {
				h.counter.heldSpend = 0
			}
			if h.model != "" && h.counter.modelHeld != nil {
				h.counter.modelHeld[h.model] -= h.amount
				if h.counter.modelHeld[h.model] <= 0 {
					delete(h.counter.modelHeld, h.model)
				}
			}
			h.counter.mu.Unlock()
			if r.durable != nil && h.holdID != "" {
				r.durable.ReleaseHold(h.orgID, h.level, h.durableKey, h.period, h.model, h.holdID)
			}
		}
	})
}

func (p *Plugin) releaseOrgHolds(rc *models.RequestContext) {
	if v, ok := p.orgHolds.LoadAndDelete(rc); ok {
		if res, ok := v.(*orgBudgetReservation); ok {
			res.Release()
		}
	}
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
	bc.largestCall = 0
	bc.periodStart = start
}

func (bc *orgBudgetCounter) currentHeld(period string, now time.Time) (float64, map[string]float64, float64) {
	bc.mu.Lock()
	defer bc.mu.Unlock()

	bc.roll(period, now)
	mh := make(map[string]float64, len(bc.modelHeld))
	for m, v := range bc.modelHeld {
		mh[m] = v
	}
	return bc.heldSpend, mh, bc.largestCall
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

// holdAmount is what a call holds of a blocking limit while it is in flight.
// A call with a price but no estimate is held at the largest call of the
// period; before there is one, at the whole limit, so that such calls run one
// at a time until the first has settled.
func (p *Plugin) holdAmount(rc *models.RequestContext, e CallEstimate, largest, limit float64) float64 {
	switch e.State {
	case Estimated:
		return e.USD
	case Unpriced:
		return unpricedCost(rc.Provider)
	}
	if amount := max(largest, p.tableEstimate(rc)); amount > 0 {
		return amount
	}
	return limit
}

// tableEstimate is a rough cost of a chat call at the budget's own prices, 0
// for any other call and for a model the table does not price.
func (p *Plugin) tableEstimate(rc *models.RequestContext) float64 {
	mp, ok := p.pricing.lookupModelPricing(rc.SpendModel())
	if !ok || !Estimable(rc) {
		return 0
	}
	promptTok, outputTok := 32, 32
	var chars int
	for _, m := range rc.Request.Messages {
		chars += len(m.Content)
	}
	promptTok = max(promptTok, chars/4)
	if rc.Request.MaxTokens != nil && *rc.Request.MaxTokens > 0 {
		outputTok = min(*rc.Request.MaxTokens, 256)
	}
	return float64(promptTok)*mp.inputPerMTok/1_000_000 + float64(outputTok)*mp.outputPerMTok/1_000_000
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
func judgeHold(limit, spent, held, amount float64, strict bool) holdVerdict {
	switch {
	case spent >= limit:
		return limitSpent
	case strict && spent+amount > limit:
		return overWorstCase
	case held > 0 && amount > 0 && spent+held+amount > limit:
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

// placeOrgHolds commits local and optional cross-replica Redis holds for all
// blocking levels checked in checkOrgHierarchicalBudgets. Caller must hold
// hc.reserveMu. Returns a refusal error (and rolls back any partial holds) if
// a cross-replica Redis hold rejects the request.
func (p *Plugin) placeOrgHolds(ctx context.Context, rc *models.RequestContext, pending []orgPendingHold, now time.Time) *models.APIError {
	if len(pending) == 0 {
		return nil
	}
	var durable budgetpkg.GlobalBudgetHoldBackend
	if dh, ok := p.redisBudget.(budgetpkg.GlobalBudgetHoldBackend); ok {
		durable = dh
	}

	var placed []orgHeldLevel
	rollback := func() {
		(&orgBudgetReservation{durable: durable, holds: placed}).Release()
	}

	for _, h := range pending {
		if h.amount <= 0 {
			continue
		}
		var holdID, durableKey string
		if durable != nil {
			holdID = fmt.Sprintf("obh-%p-%d-%d", p, now.UnixNano(), p.orgHoldSeq.Add(1))
			durableKey = redisKeyPart(h.key)
			_, allowed, ok := durable.ReserveHold(h.orgID, h.level, durableKey, h.period, h.model, holdID, h.amount, h.limit, h.modelLimit, p.orgHoldTTL(ctx), h.admitLone)
			// With no answer (!ok) the script may still have run: the id is
			// kept, so the release takes back what it may hold.
			if ok && !allowed {
				rollback()
				limit := h.limit
				if limit <= 0 {
					limit = h.modelLimit
				}
				// Another replica may have spent the limit since it was read
				// here; the retry is then told so.
				return holdsFullRefusal(rc, h.level, h.key, h.period, limit, now)
			}
		}

		h.counter.mu.Lock()
		h.counter.heldSpend += h.amount
		if h.model != "" {
			if h.counter.modelHeld == nil {
				h.counter.modelHeld = make(map[string]float64)
			}
			h.counter.modelHeld[h.model] += h.amount
		}
		h.counter.mu.Unlock()

		placed = append(placed, orgHeldLevel{
			counter:    h.counter,
			orgID:      h.orgID,
			level:      h.level,
			key:        h.key,
			durableKey: durableKey,
			period:     h.period,
			model:      h.model,
			amount:     h.amount,
			holdID:     holdID,
		})
	}

	if len(placed) > 0 {
		res := &orgBudgetReservation{durable: durable, holds: placed}
		p.orgHolds.Store(rc, res)
		rc.AddFinalizer(func() {
			p.releaseOrgHolds(rc)
		})
	}
	return nil
}
