package guardrails

import (
	"context"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// noteRulesRead keeps the model under which the organization's checks and the configured
// rules read the request.
func noteRulesRead(ctx context.Context, rc *models.RequestContext) {
	if read := requestForChecks(ctx, rc); read != nil {
		rc.RulesRead = read.Model
	}
}

// AdmitSecondModel asks the rules that block and that decide about the model by computing
// alone about a second model, which the request would go to after the first one failed. Its
// names are the one that is sent and the one without its provider in front. A rule that
// names it refuses the attempt (Route). A list of allowed models without it does not: such
// a request is answered today, and the log says so (noteUnlisted). No other check runs
// again: it can cost, count or call somebody, and has read the same request before.
func (p *GuardrailPlugin) AdmitSecondModel(ctx context.Context, rc *models.RequestContext, names ...string) *models.APIError {
	now := requestForChecks(ctx, rc)
	if now == nil || rc.RulesRead == "" {
		return nil
	}
	read := *now
	read.Model = rc.RulesRead
	input := &CheckInput{
		Request:            &read,
		SentFields:         sentFields(rc),
		Metadata:           checkMetadata(rc),
		CallerMetadataKeys: rc.CustomMetadataKeys,
		Route:              Route{Names: names, Another: true},
	}
	if p.engine != nil && p.engine.PreCount() > 0 {
		if key, asked, err := p.resolvePolicy(rc); err == nil {
			result := p.engine.runModelRules(ctx, input, key, asked)
			if result.Blocked {
				return p.processResult(rc, result).Error
			}
			for _, name := range result.Unlisted {
				noteUnlisted(rc, models.GuardrailResult{}, name)
			}
		}
	}
	return p.secondModelOfOrg(ctx, rc, input)
}

// runModelRules is RunPre with nothing but the rules that AdmitSecondModel asks.
func (e *Engine) runModelRules(ctx context.Context, input *CheckInput, p *policy.Policy, rp policy.RequestPolicy) *PipelineResult {
	var rules []resolvedRule
	for _, rule := range e.preGuardrails {
		if action, _, skip := effectiveRule(rule, p, rp); !skip && action == ActionBlock && rule.mode != "async" && readsModel(rule.guardrail) {
			rules = append(rules, rule)
		}
	}
	return e.run(ctx, StagePre, rules, input, p, rp, false)
}

func (p *GuardrailPlugin) secondModelOfOrg(ctx context.Context, rc *models.RequestContext, input *CheckInput) *models.APIError {
	orgID := rc.Metadata["org_id"]
	if p.tenantStore == nil || orgID == "" {
		return nil
	}
	snap := p.orgSnapshotFor(rc, orgID)
	cfg := snap.guardrailConfig()
	if cfg == nil {
		return nil
	}
	var checks []orgCheck
	for _, c := range p.collectOrgChecks(snap, StagePre) {
		if c.action = orgCheckAction(c.check, c.g); c.action == ActionBlock && readsModel(c.g) {
			checks = append(checks, c)
		}
	}
	if len(checks) == 0 {
		return nil
	}
	timeout := p.defaultTimeout
	if cfg.TimeoutMs > 0 {
		timeout = time.Duration(cfg.TimeoutMs) * time.Millisecond
	}
	failOpen := p.engine != nil && p.engine.FailOpen()
	if cfg.FailOpen != nil {
		failOpen = *cfg.FailOpen
	}
	outcomes, blocks := p.runOrgChecksSequential(ctx, checks, func(Guardrail) *CheckInput { return input }, timeout, failOpen)
	if blocks < 0 {
		noteAllUnlisted(rc, models.GuardrailResult{PolicyName: "Organization guardrails", PolicyScope: "org"}, checks, outcomes)
		return nil
	}
	result := &PipelineResult{}
	p.recordOrgOutcome(result, orgID, rc, checks[blocks], outcomes[blocks], nil)
	return p.refusedByOrg(rc, StagePre, checks[blocks], outcomes[blocks], result)
}

func readsModel(g Guardrail) bool {
	rule, ok := g.(ModelRule)
	return ok && rule.ReadsModel()
}
