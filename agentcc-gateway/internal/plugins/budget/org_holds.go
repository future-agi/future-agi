package budget

import (
	"fmt"
	"math"
	"net/http"
	"sync"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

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
}

type orgHeldLevel struct {
	counter *orgBudgetCounter
	model   string
	amount  float64
}

type orgBudgetReservation struct {
	once  sync.Once
	holds []orgHeldLevel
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
	if canon := canonicalModel(model); canon != "" && canon != model {
		if mp, ok := p.pricing[canon]; ok {
			return mp, true
		}
	}
	return modelPricing{}, false
}

// estimateOrgHoldAmount computes a conservative in-flight hold for a request
// against a hard per-org/key budget level so concurrent bursts cannot slip past
// the ceiling before ProcessResponse settles actual cost.
func (p *Plugin) estimateOrgHoldAmount(rc *models.RequestContext, model string, observedMax float64) float64 {
	var est float64
	if rc != nil && rc.Request != nil && p.pricing != nil {
		if _, ok := p.pricing.lookupModelPricing(model); ok {
			promptChars := 0
			for _, m := range rc.Request.Messages {
				promptChars += len(m.Content)
			}
			promptToks := promptChars / 4
			if promptToks < 1 {
				promptToks = 1
			}
			outToks := 0
			if rc.Request.MaxTokens != nil && *rc.Request.MaxTokens > 0 {
				outToks = *rc.Request.MaxTokens
			} else if rc.Request.MaxCompletionTokens != nil && *rc.Request.MaxCompletionTokens > 0 {
				outToks = *rc.Request.MaxCompletionTokens
			} else {
				outToks = 256
			}
			if c, ok := p.pricing.calculateCost(model, promptToks, outToks); ok && c > est {
				est = c
			}
		}
	}
	if observedMax > est {
		est = observedMax
	}
	if est <= 0 || math.IsNaN(est) || math.IsInf(est, 0) {
		return 0
	}
	return models.SpendUSD(est)
}

// reserveOrgHolds atomically reserves in-flight holds across every hard budget
// level collected for rc. If any level would exceed its limit (or per-model
// limit), all previously acquired holds are rolled back and a 429 APIError is
// returned.
func (p *Plugin) reserveOrgHolds(rc *models.RequestContext, pending []orgPendingHold, now time.Time) *models.APIError {
	if len(pending) == 0 {
		return nil
	}
	explicitMaxTokens := rc != nil && rc.Request != nil &&
		((rc.Request.MaxTokens != nil && *rc.Request.MaxTokens > 0) ||
			(rc.Request.MaxCompletionTokens != nil && *rc.Request.MaxCompletionTokens > 0))
	res := &orgBudgetReservation{holds: make([]orgHeldLevel, 0, len(pending))}
	for _, h := range pending {
		if h.amount <= 0 || h.counter == nil {
			continue
		}
		h.counter.mu.Lock()
		start := budgetpkg.PeriodStart(h.period, now)
		if start.After(h.counter.periodStart) {
			h.counter.totalSpend = 0
			h.counter.modelSpend = make(map[string]float64)
			h.counter.heldSpend = 0
			h.counter.modelHeld = make(map[string]float64)
			h.counter.observedMax = 0
			h.counter.periodStart = start
		}
		effTotal := h.counter.totalSpend + h.counter.heldSpend
		holdAmt := h.amount
		if h.limit > 0 {
			if effTotal >= h.limit {
				h.counter.mu.Unlock()
				res.Release()
				rc.Metadata["org_budget_blocked"] = "true"
				return &models.APIError{
					Status:  http.StatusTooManyRequests,
					Type:    models.ErrTypeRateLimit,
					Code:    "org_budget_exceeded",
					Message: fmt.Sprintf("%s '%s' budget exceeded: spent+held $%.4f exceeds $%.4f %s limit", h.level, h.key, effTotal, h.limit, h.period),
				}
			}
			if effTotal+holdAmt > h.limit {
				if h.counter.heldSpend > 0 || explicitMaxTokens {
					h.counter.mu.Unlock()
					res.Release()
					rc.Metadata["org_budget_blocked"] = "true"
					return &models.APIError{
						Status:  http.StatusTooManyRequests,
						Type:    models.ErrTypeRateLimit,
						Code:    "org_budget_exceeded",
						Message: fmt.Sprintf("%s '%s' budget exceeded: spent+held $%.4f + hold $%.4f exceeds $%.4f %s limit", h.level, h.key, effTotal, holdAmt, h.limit, h.period),
					}
				}
				// Solo request without an explicit max_tokens ceiling: clamp the
				// heuristic hold to remaining budget so the request is admitted
				// while blocking concurrent bursts until it settles.
				holdAmt = h.limit - effTotal
			}
		}
		if h.model != "" && h.modelLimit > 0 {
			effModel := h.counter.modelSpend[h.model] + h.counter.modelHeld[h.model]
			if effModel >= h.modelLimit {
				h.counter.mu.Unlock()
				res.Release()
				rc.Metadata["org_budget_blocked"] = "true"
				return &models.APIError{
					Status:  http.StatusTooManyRequests,
					Type:    models.ErrTypeRateLimit,
					Code:    "org_budget_exceeded",
					Message: fmt.Sprintf("%s '%s' per-model budget exceeded: model '%s' spent+held $%.4f exceeds $%.4f %s limit", h.level, h.key, h.model, effModel, h.modelLimit, h.period),
				}
			}
			if effModel+holdAmt > h.modelLimit {
				if h.counter.modelHeld[h.model] > 0 || explicitMaxTokens {
					h.counter.mu.Unlock()
					res.Release()
					rc.Metadata["org_budget_blocked"] = "true"
					return &models.APIError{
						Status:  http.StatusTooManyRequests,
						Type:    models.ErrTypeRateLimit,
						Code:    "org_budget_exceeded",
						Message: fmt.Sprintf("%s '%s' per-model budget exceeded: model '%s' spent+held $%.4f + hold $%.4f exceeds $%.4f %s limit", h.level, h.key, h.model, effModel, holdAmt, h.modelLimit, h.period),
					}
				}
				if rem := h.modelLimit - effModel; rem < holdAmt {
					holdAmt = rem
				}
			}
		}
		h.counter.heldSpend += holdAmt
		if h.model != "" {
			if h.counter.modelHeld == nil {
				h.counter.modelHeld = make(map[string]float64)
			}
			h.counter.modelHeld[h.model] += holdAmt
		}
		h.counter.mu.Unlock()

		res.holds = append(res.holds, orgHeldLevel{
			counter: h.counter,
			model:   h.model,
			amount:  holdAmt,
		})
	}
	if len(res.holds) > 0 {
		if prev, loaded := p.orgHolds.Swap(rc, res); loaded {
			if prevRes, ok := prev.(*orgBudgetReservation); ok {
				prevRes.Release()
			}
		}
	}
	return nil
}

// extractKeyIdentifiers returns the distinct non-empty key identifiers
// (auth_key_name, auth_key_id, auth_key_prefix) so key budgets keyed by any of
// them are enforced and recorded.
func extractKeyIdentifiers(rc *models.RequestContext) []string {
	if rc == nil {
		return nil
	}
	var out []string
	seen := make(map[string]struct{}, 3)
	for _, k := range []string{
		rc.Metadata["auth_key_name"],
		rc.Metadata["auth_key_id"],
		rc.Metadata["auth_key_prefix"],
	} {
		if k == "" {
			continue
		}
		if _, dup := seen[k]; dup {
			continue
		}
		seen[k] = struct{}{}
		out = append(out, k)
	}
	return out
}
