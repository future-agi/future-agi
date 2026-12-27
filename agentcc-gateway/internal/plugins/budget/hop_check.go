package budget

import (
	"context"
	"fmt"
	"strings"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// CheckHop holds a hop of the request (a gateway failover pick or a model
// fallback, OME-1057) to the per-model budgets of the model the hop sends,
// as the first target was held to its own: the global tracker's levels and
// the org's hierarchical levels with a per-model limit for model. The hop's
// spend is booked under that model, so a model whose budget is spent is
// never reached by moving to it. It takes no cap or slot. At the global
// tracker's levels it holds the hop's estimate against the per-model limit,
// less what the request holds of that model already, until the request ends. When
// less than that is left and no other call holds any of the limit, the hop is sent
// and holds what is left.
// Before ProcessRequest, after ProcessResponse (a mirror's target) and in a
// dry run it only reads what is spent and held, whatever the hop costs. A
// level past its per-model limit refuses the hop when it blocks; a throttle
// level already throttled the request, and a warn level only warns. The
// refusal names the requested model, not the hop's.
//
// Until the spend seed succeeds (or while the org is a held late org), the
// hop is held to every blocking org, team, user, key and tag level of a
// period not read yet exactly as the first attempt is (unseededBudget):
// that level's counter starts from zero, so an exhausted budget would admit
// the hop's call.
func (p *Plugin) CheckHop(ctx context.Context, rc *models.RequestContext, providerID string, model string) *models.APIError {
	if model == "" || models.PlatformFunded(rc) || rc.Flags.NoSpend {
		return nil
	}
	sent := model
	model = budgetpkg.CanonicalModel(model)
	id := extractIdentity(rc)
	if p.enabled && p.tracker != nil {
		// Until the spend seed succeeds, a node level with a limit for the
		// hop's model fails closed as the first target's did (OME-1159).
		hopID := id
		hopID.model = model
		if err := p.nodeSeedHold(rc, hopID); err != nil {
			return err
		}
		var est float64
		longPrompt := false
		if p.estimate != nil && isChat(rc) && rc.Request != nil {
			// A provider can have a price for the name that is sent, and none for
			// the one without its first part: openai/gpt-4o at a router. The first
			// name with a price counts, also when it is 0: the model is free there.
			names := []string{sent}
			if model != sent {
				names = append(names, model)
			}
			if trimmed := strings.TrimPrefix(sent, providerID+"/"); providerID != "" && trimmed != sent && trimmed != model {
				names = append(names, trimmed)
			}
			for _, name := range names {
				if e := p.estimate(ctx, rc, Attempt{Provider: providerID, Model: name}); e.State == Estimated {
					est, longPrompt = e.USD, e.LongPrompt
					break
				}
			}
		}
		var result budgetpkg.CheckResult
		var hold *budgetpkg.Reservation
		own, started := p.trackerHoldsOf(rc)
		if !started {
			result = p.tracker.CheckBudgetUsers(id.team, id.users, id.keyName, model, id.tags)
		} else {
			result, hold = p.tracker.ReserveModelHoldUsers(id.team, id.users, id.keyName, model, id.tags, est, own)
		}
		if !result.Allowed {
			scope := fmt.Sprintf("a fallback model of '%s'", rc.Model)
			msg := fmt.Sprintf("budget exceeded: the per-model budget of a model the request for model '%s' would fall back to is spent", rc.Model)
			if result.OnEstimate {
				return trackerEstimateBlock(scope, msg, est, result.Left, longPrompt, result.BlockedPeriod, result.BlockedPeriodStart, p.clock())
			}
			return trackerBudgetBlock(scope, msg, result.BlockedPeriod, result.BlockedPeriodStart, p.clock())
		}
		if hold != nil {
			p.addTrackerHold(rc, hold)
		}
	}
	if p.tenantStore == nil {
		return nil
	}
	orgID := rc.Metadata[tenant.MetadataKeyOrgID]
	if orgID == "" {
		return nil
	}
	orgCfg := p.tenantStore.Get(orgID)
	if orgCfg == nil || orgCfg.Budgets == nil || !orgCfg.Budgets.Enabled {
		return nil
	}
	budgets := orgCfg.Budgets
	isProvider := orgProviderMatcher(orgCfg)
	canon := func(m string) string {
		return budgetpkg.CanonicalModelWithProviders(m, isProvider)
	}
	orgModel := canon(sent)
	defaultPeriod := budgets.DefaultPeriod
	if defaultPeriod == "" {
		defaultPeriod = "monthly"
	}
	if budgets.OrgLimit > 0 {
		if err := p.unseededBudget(orgLevelCheck{orgID: orgID, level: "org", period: orgBudgetPeriod(budgets), action: budgets.OrgBudgetAction()}); err != nil {
			return err
		}
	}
	hc := p.getOrgHierarchy(orgID)
	now := p.clock()
	level := func(name, counted, key string, lc *tenant.BudgetLevelConfig) *models.APIError {
		if !enforcedLevel(lc) {
			return nil
		}
		period := lc.Period
		if period == "" {
			period = defaultPeriod
		}
		if lc.Limit > 0 {
			if err := p.unseededBudget(orgLevelCheck{orgID: orgID, level: name, key: key, period: period, action: lc.LevelAction()}); err != nil {
				return err
			}
		}
		limit, ok := perModelLimit(lc.PerModel, orgModel, isProvider)
		if !ok || limit <= 0 {
			return nil
		}
		// Only a level that blocks refuses the hop: past its limit a
		// throttle level has already throttled the request in the
		// pipeline, and a warn level only warns.
		if lc.LevelAction() != tenant.BudgetActionBlock {
			return nil
		}
		_, modelSpend := p.getCounterSpendWithRedis(hc.getOrCreateCounter(counted, key), orgID, counted, key, period, now)
		if canonicalModelSpend(modelSpend, canon, orgModel) < limit {
			return nil
		}
		detail := fmt.Sprintf("%s '%s' per-model budget exceeded for model '%s' as routed", name, key, rc.Model)
		effectivePeriod := budgetpkg.RefusalPeriod(period)
		return orgBudgetBlock(orgScope(name, key), detail, effectivePeriod, budgetpkg.PeriodStart(effectivePeriod, now), now)
	}
	if id.team != "" && budgets.Teams != nil {
		if err := level("team", "team", id.team, budgets.Teams[id.team]); err != nil {
			return err
		}
	}
	if budgets.Users != nil {
		for _, user := range id.users {
			if err := level("user", "user", user, budgets.Users[user]); err != nil {
				return err
			}
		}
	}
	if budgets.Keys != nil {
		for _, keyKey := range id.keyKeys() {
			if err := level("key", "key", keyKey, budgets.Keys[keyKey]); err != nil {
				return err
			}
		}
	}
	if budgets.Tags != nil {
		for _, tagKey := range id.tagKeys() {
			if err := level(levelTag, levelTag, tagKey, budgets.Tags[tagKey]); err != nil {
				return err
			}
		}
		for _, tagKey := range RequestTagKeys(rc) {
			if lc := budgets.Tags[tagKey]; lc.HoldsRequestTags() {
				if err := level(levelTag, LevelRequestTag, tagKey, lc); err != nil {
					return err
				}
			}
		}
	}
	return nil
}

// AdmitModel implements pipeline.ModelAdmission.
func (p *Plugin) AdmitModel(ctx context.Context, rc *models.RequestContext, model string) *models.APIError {
	return p.CheckHop(ctx, rc, "", model)
}
