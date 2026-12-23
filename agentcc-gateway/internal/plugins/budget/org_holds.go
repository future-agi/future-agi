package budget

import (
	"fmt"
	"math"
	"strings"
	"sync"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const orgHoldTTL = 2 * time.Minute

type orgHoldKey struct {
	level string
	key   string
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
	limitGuard bool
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
	limitGuard bool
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

// orgSettleHolds returns each budget level's own non-guard reservation amount.
// Full-limit concurrency guard holds (limitGuard=true) protect in-flight bursts
// only and are never settled as recorded spend.
func (p *Plugin) orgSettleHolds(rc *models.RequestContext) map[orgHoldKey]float64 {
	v, ok := p.orgHolds.Load(rc)
	if !ok {
		return nil
	}
	res, ok := v.(*orgBudgetReservation)
	if !ok || res == nil {
		return nil
	}
	var holds map[orgHoldKey]float64
	for _, h := range res.holds {
		if h.limitGuard || h.amount <= 0 {
			continue
		}
		if holds == nil {
			holds = make(map[orgHoldKey]float64, len(res.holds))
		}
		k := orgHoldKey{level: h.level, key: h.key}
		if h.amount > holds[k] {
			holds[k] = h.amount
		}
	}
	return holds
}

func maxNonGuardOrgHold(holds map[orgHoldKey]float64) float64 {
	var maxAmt float64
	for _, amt := range holds {
		if amt > maxAmt {
			maxAmt = amt
		}
	}
	return maxAmt
}

func (p *Plugin) releaseOrgHolds(rc *models.RequestContext) {
	if v, ok := p.orgHolds.LoadAndDelete(rc); ok {
		if res, ok := v.(*orgBudgetReservation); ok {
			res.Release()
		}
	}
}

func (bc *orgBudgetCounter) currentHeld(period string, now time.Time) (float64, map[string]float64, float64) {
	bc.mu.Lock()
	defer bc.mu.Unlock()

	start := budgetpkg.PeriodStart(period, now)
	if start.After(bc.periodStart) {
		bc.totalSpend = 0
		bc.modelSpend = make(map[string]float64)
		bc.heldSpend = 0
		bc.modelHeld = make(map[string]float64)
		bc.observedMax = 0
		bc.periodStart = start
	}
	mh := make(map[string]float64, len(bc.modelHeld))
	for m, v := range bc.modelHeld {
		mh[m] = v
	}
	return bc.heldSpend, mh, bc.observedMax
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

// concurrencyHoldEstimate returns the USD amount reserved while a request is
// in flight against a hard org/key/team/user/tag budget level so concurrent
// bursts cannot overshoot without bound.
func (p *Plugin) concurrencyHoldEstimate(rc *models.RequestContext, observedMax, limit, explicitEstimate float64) (float64, bool) {
	if explicitEstimate > 0 {
		return explicitEstimate, false
	}
	var est float64
	if p.estimate != nil {
		if usd, ok := p.estimate(rc); ok && usd > 0 {
			est = usd
		}
	}
	if est <= 0 && p.pricing != nil {
		if mp, ok := p.pricing.lookupModelPricing(rc.SpendModel()); ok {
			promptTok := 32
			outputTok := 32
			if rc.Request != nil {
				var chars int
				for _, m := range rc.Request.Messages {
					chars += len(m.Content)
				}
				if chars/4 > promptTok {
					promptTok = chars / 4
				}
				if rc.Request.MaxTokens != nil && *rc.Request.MaxTokens > 0 {
					outputTok = *rc.Request.MaxTokens
					if outputTok > 256 {
						outputTok = 256
					}
				}
			}
			est = float64(promptTok)*mp.inputPerMTok/1_000_000 + float64(outputTok)*mp.outputPerMTok/1_000_000
		}
	}
	if observedMax > est {
		est = observedMax
	}
	limitGuard := false
	if est <= 0 && limit > 0 {
		// Unpriced model with no prior settled spend: hold the full limit for
		// the first in-flight call so an unbounded burst cannot race past it
		// before the first call settles and records its actual cost.
		est = limit
		limitGuard = true
	}
	if math.IsNaN(est) || math.IsInf(est, 0) || est < 0 {
		return 0, false
	}
	return est, limitGuard
}

// placeOrgHolds commits local and optional cross-replica Redis holds for all
// blocking levels checked in checkOrgHierarchicalBudgets. Caller must hold
// hc.reserveMu. Returns a refusal error (and rolls back any partial holds) if
// a cross-replica Redis hold rejects the request.
func (p *Plugin) placeOrgHolds(rc *models.RequestContext, pending []orgPendingHold, now time.Time) *models.APIError {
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
			_, allowed, ok := durable.ReserveHold(h.orgID, h.level, durableKey, h.period, h.model, holdID, h.amount, h.limit, h.modelLimit, orgHoldTTL)
			if ok && !allowed {
				rollback()
				refusalLevel := budgetpkg.RefusalLevel(h.level, h.key)
				period := budgetpkg.RefusalPeriod(h.period)
				start := budgetpkg.PeriodStart(period, now)
				rc.Metadata["org_budget_blocked"] = "true"
				stampRefusal(rc, refusalLevel, period, start, "block")
				msg := fmt.Sprintf("org budget exceeded: concurrent limit reached for $%s %s limit", usdAmount(h.limit), h.period)
				if h.level != "org" {
					msg = fmt.Sprintf("%s '%s' budget exceeded: concurrent limit reached for $%s %s limit", h.level, h.key, usdAmount(h.limit), h.period)
				}
				return orgBudgetBlock(orgScope(h.level, h.key), msg, period, start, now)
			}
			if !ok {
				holdID = ""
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
			limitGuard: h.limitGuard,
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
