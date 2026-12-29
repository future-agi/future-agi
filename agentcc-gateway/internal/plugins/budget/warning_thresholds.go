package budget

import (
	"encoding/json"
	"fmt"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// MetadataKeyBudgetWarnings carries JSON-encoded threshold crossings recorded
// for this request so downstream log ingestion raises budget.warning webhooks
// and email alerts once per budget, period, and threshold.
const MetadataKeyBudgetWarnings = "budget_warnings"

// BudgetWarning describes one budget threshold crossing in the current period.
type BudgetWarning struct {
	Level       string  `json:"level"`
	Period      string  `json:"period"`
	PeriodStart string  `json:"period_start"`
	Threshold   float64 `json:"threshold"`
	Spend       float64 `json:"spend"`
	Limit       float64 `json:"limit"`
}

func warningThresholdKey(threshold float64) string {
	return fmt.Sprintf("%.6f", threshold)
}

// claimWarningThresholds records each configured threshold in thresholds that
// spend has reached or exceeded and that has not yet been warned in the
// counter's current period. Rolling into a new period clears warnedThresholds
// and re-arms every threshold.
func (bc *orgBudgetCounter) claimWarningThresholds(
	level, key, period string,
	now time.Time,
	spend, limit float64,
	thresholds []float64,
) []BudgetWarning {
	if bc == nil || limit <= 0 || len(thresholds) == 0 {
		return nil
	}
	normPeriod := budgetpkg.RefusalPeriod(period)
	start := budgetpkg.PeriodStart(normPeriod, now)
	refusalLevel := budgetpkg.RefusalLevel(level, key)

	bc.mu.Lock()
	defer bc.mu.Unlock()

	bc.roll(normPeriod, now)
	var crossed []BudgetWarning
	for _, th := range thresholds {
		if th <= 0 || th > 1 || spend < limit*th {
			continue
		}
		thKey := warningThresholdKey(th)
		if bc.warnedThresholds == nil {
			bc.warnedThresholds = make(map[string]struct{}, len(thresholds))
		}
		if _, already := bc.warnedThresholds[thKey]; already {
			continue
		}
		bc.warnedThresholds[thKey] = struct{}{}
		crossed = append(crossed, BudgetWarning{
			Level:       refusalLevel,
			Period:      normPeriod,
			PeriodStart: budgetpkg.FormatPeriodStart(start),
			Threshold:   th,
			Spend:       spend,
			Limit:       limit,
		})
	}
	return crossed
}

// appendBudgetWarnings appends newly crossed threshold warnings to rc.Metadata
// without clobbering warnings already recorded by other budget levels on the
// same request.
func appendBudgetWarnings(rc *models.RequestContext, warnings []BudgetWarning) {
	if rc == nil || len(warnings) == 0 {
		return
	}
	if rc.Metadata == nil {
		rc.Metadata = make(map[string]string)
	}
	var existing []BudgetWarning
	if raw := rc.Metadata[MetadataKeyBudgetWarnings]; raw != "" {
		_ = json.Unmarshal([]byte(raw), &existing)
	}
	existing = append(existing, warnings...)
	if encoded, err := json.Marshal(existing); err == nil {
		rc.Metadata[MetadataKeyBudgetWarnings] = string(encoded)
	}
	rc.Metadata["org_budget_warning"] = "true"
}

// evaluateOrgSpendWarnings checks every applicable org budget level after
// recording a request's spend and stamps any newly crossed thresholds onto rc.
func (p *Plugin) evaluateOrgSpendWarnings(
	budgets *tenant.BudgetsConfig,
	orgID string,
	rc *models.RequestContext,
	now time.Time,
) {
	if budgets == nil || !budgets.Enabled || rc == nil {
		return
	}
	hc := p.getOrgHierarchy(orgID)
	id := extractIdentity(rc)
	defaultPeriod := budgets.DefaultPeriod
	if defaultPeriod == "" {
		defaultPeriod = "monthly"
	}
	orgDefaultWarn := budgets.WarnFraction()

	check := func(level, counted, key, period string, limit float64, thresholds []float64) {
		if limit <= 0 || len(thresholds) == 0 {
			return
		}
		if period == "" {
			period = defaultPeriod
		}
		counterLevel := level
		if counted != "" {
			counterLevel = counted
		}
		bc := hc.getOrCreateCounter(counterLevel, key)
		spend, _ := p.getCounterSpendWithRedis(bc, orgID, counterLevel, key, period, now)
		if crossed := bc.claimWarningThresholds(level, key, period, now, spend, limit, thresholds); len(crossed) > 0 {
			appendBudgetWarnings(rc, crossed)
		}
	}

	if budgets.OrgLimit > 0 {
		check("org", "", "", orgBudgetPeriod(budgets), budgets.OrgLimit, budgets.WarnFractions())
	}
	checkLevelCfg := func(level, counted, key string, lc *tenant.BudgetLevelConfig) {
		if lc == nil || lc.Limit <= 0 {
			return
		}
		check(level, counted, key, lc.Period, lc.Limit, lc.LevelWarnFractions(orgDefaultWarn))
	}
	if id.team != "" && budgets.Teams != nil {
		checkLevelCfg("team", "", id.team, budgets.Teams[id.team])
	}
	if budgets.Users != nil {
		for _, user := range id.users {
			checkLevelCfg("user", "", user, budgets.Users[user])
		}
	}
	if budgets.Keys != nil {
		for _, keyKey := range id.keyKeys() {
			checkLevelCfg("key", "", keyKey, budgets.Keys[keyKey])
		}
	}
	if budgets.Tags != nil {
		for _, tagKey := range id.tagKeys() {
			checkLevelCfg(levelTag, "", tagKey, budgets.Tags[tagKey])
		}
		for _, tagKey := range RequestTagKeys(rc) {
			if lc := budgets.Tags[tagKey]; lc.HoldsRequestTags() {
				checkLevelCfg(levelTag, LevelRequestTag, tagKey, lc)
			}
		}
	}
}
