package tenant

import (
	"slices"
	"strings"
)

// R7-BUDGET accessors for the budgets section: what each level does past its
// limit, its throttle rate, and the fraction of the limit at which it warns.

// Budget actions past a limit.
const (
	BudgetActionWarn     = "warn"
	BudgetActionBlock    = "block"
	BudgetActionThrottle = "throttle"
)

// DefaultBudgetThrottleRPM is throttle_rpm when a throttle level sets none
// (contract K9).
const DefaultBudgetThrottleRPM = 1

// DefaultBudgetWarnThreshold is warn_threshold when the org sets none or one
// outside (0, 1].
const DefaultBudgetWarnThreshold = 0.8

// OrgBudgetAction is what the org budget (org_limit) does past its limit:
// "throttle" when its action says so, else "block" with hard_limit, else
// "warn".
func (b *BudgetsConfig) OrgBudgetAction() string {
	if b == nil {
		return BudgetActionWarn
	}
	return budgetAction(b.Action, b.HardLimit)
}

// OrgThrottleRPM is the org budget's throttle rate, at least 1.
func (b *BudgetsConfig) OrgThrottleRPM() int {
	if b == nil {
		return DefaultBudgetThrottleRPM
	}
	return throttleRPM(b.ThrottleRPM)
}

// WarnFraction is the org's warn_threshold, or DefaultBudgetWarnThreshold.
// 1 (Set Budget's Alert Threshold 100%) warns once the limit is reached.
func (b *BudgetsConfig) WarnFraction() float64 {
	if b == nil || b.WarnThreshold <= 0 || b.WarnThreshold > 1 {
		return DefaultBudgetWarnThreshold
	}
	return b.WarnThreshold
}

// WarnFractions returns sorted, unique org-level alert fractions in (0, 1].
// When AlertThresholds contains valid fractions those are used; otherwise it
// falls back to []float64{b.WarnFraction()}.
func (b *BudgetsConfig) WarnFractions() []float64 {
	if b != nil && len(b.AlertThresholds) > 0 {
		if valid := normalizeWarnFractions(b.AlertThresholds); len(valid) > 0 {
			return valid
		}
	}
	return []float64{b.WarnFraction()}
}

// LevelAction is what the level does past its limit: "throttle" when its
// action says so, else "block" when hard (nil hard is true), else "warn".
func (b *BudgetLevelConfig) LevelAction() string {
	if b == nil {
		return BudgetActionBlock
	}
	return budgetAction(b.Action, b.Hard == nil || *b.Hard)
}

// HoldsRequestTags reports whether a tag budget is held to the spend of every
// request that carries its tag (RequestTags). One that only warns refuses
// nothing, so it needs no new save for that.
func (b *BudgetLevelConfig) HoldsRequestTags() bool {
	return b != nil && (b.RequestTags || b.LevelAction() == BudgetActionWarn)
}

// HoldsPerModelAlone reports whether the level's per_model limits hold calls when
// it has no limit of its own: where the budget says so, and on a tag budget that
// was saved since its request_tags are known.
func (b *BudgetLevelConfig) HoldsPerModelAlone() bool {
	return b != nil && (b.PerModelAlone || b.RequestTags)
}

// LevelThrottleRPM is the level's throttle rate, at least 1.
func (b *BudgetLevelConfig) LevelThrottleRPM() int {
	if b == nil {
		return DefaultBudgetThrottleRPM
	}
	return throttleRPM(b.ThrottleRPM)
}

// LevelWarnFraction is the fraction of the level's limit at which it warns:
// the lowest of the level's own alert_thresholds inside (0, 1] when it sets
// any (Thresholds), else orgDefault.
func (b *BudgetLevelConfig) LevelWarnFraction(orgDefault float64) float64 {
	if b == nil || len(b.AlertThresholds) == 0 {
		return orgDefault
	}
	lowest := 0.0
	for _, f := range b.Thresholds() {
		if f > 0 && f <= 1 && (lowest == 0 || f < lowest) {
			lowest = f
		}
	}
	if lowest == 0 {
		return orgDefault
	}
	return lowest
}

// LevelWarnFractions returns sorted, unique alert fractions in (0, 1] for this
// level, falling back to []float64{orgDefault} when none are configured.
func (b *BudgetLevelConfig) LevelWarnFractions(orgDefault float64) []float64 {
	if b != nil && len(b.AlertThresholds) > 0 {
		if valid := normalizeWarnFractions(b.AlertThresholds); len(valid) > 0 {
			return valid
		}
	}
	if orgDefault > 0 && orgDefault <= 1 {
		return []float64{orgDefault}
	}
	return []float64{DefaultBudgetWarnThreshold}
}

func normalizeWarnFractions(raw []float64) []float64 {
	valid := make([]float64, 0, len(raw))
	for _, f := range raw {
		if f > 0 && f <= 1 {
			valid = append(valid, f)
		}
	}
	if len(valid) == 0 {
		return nil
	}
	slices.Sort(valid)
	return slices.Compact(valid)
}

func budgetAction(action string, hard bool) string {
	if strings.EqualFold(strings.TrimSpace(action), BudgetActionThrottle) {
		return BudgetActionThrottle
	}
	if hard {
		return BudgetActionBlock
	}
	return BudgetActionWarn
}

func throttleRPM(n int) int {
	if n < 1 {
		return DefaultBudgetThrottleRPM
	}
	return n
}
