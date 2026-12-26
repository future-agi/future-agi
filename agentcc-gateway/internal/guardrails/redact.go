package guardrails

import (
	"context"
	"slices"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The action redact promises that what the check matches does not reach the
// provider. So a check whose action it is runs as a check that rewrites the
// request, as one with a remediation in its config does: on a copy of the
// messages, before the checks that only read, with its rewrite written into
// the request the provider gets. When the rewrite is not made (the check
// timed out or failed, the request cannot be read, or the rewrite cannot be
// written) the request is refused, whatever fail_open says.

// redactChecks names the check types that take the action redact: their
// guardrails are InputRemediators (the console's list is redact in
// api_contracts/gateway/guardrail-check-actions.json). The names are needed
// where a check could not be built, so there is no guardrail to ask.
var redactChecks = map[string]bool{
	"keyword-blocklist": true,
	"pii-detection":     true,
	"secret-detection":  true,
}

// takesRedact says whether the action redact makes g rewrite the request. On
// any other check the action runs as log.
func takesRedact(g Guardrail) bool {
	switch g := g.(type) {
	case nil:
		return false
	case unbuiltOrgCheck:
		return redactChecks[g.name]
	case unavailableKeyPolicyCheck:
		return redactChecks[g.name]
	case invalidSelectedThreshold:
		return takesRedact(g.Guardrail)
	}
	_, ok := g.(InputRemediator)
	return ok
}

// redactingCheck is a check whose action is redact: it rewrites the request
// it reads when it matches above its threshold.
type redactingCheck struct {
	Guardrail
	threshold float64
}

func (redactingCheck) MutatesInput() bool    { return true }
func (redactingCheck) RewritesRequest() bool { return true }

func (g redactingCheck) Check(ctx context.Context, input *CheckInput) *CheckResult {
	if input == nil || input.Request == nil {
		return g.Guardrail.Check(ctx, input)
	}
	own, req := *input, *input.Request
	req.Messages = copyMessages(req.Messages)
	own.Request, own.Action = &req, ActionRedact
	cr := g.Guardrail.Check(ctx, &own)
	if cr == nil || cr.Err != nil {
		return cr
	}
	triggered := shouldTrigger(cr, g.threshold)
	if triggered && cr.Unwritten {
		return &CheckResult{Err: errUnwritten, Score: 1, Message: errUnwritten.Error()}
	}
	if triggered || mutatesInput(g.Guardrail) {
		input.Request.Messages = req.Messages
	}
	return cr
}

// redacting is g as a check on the request with this action and threshold
// runs: a redactingCheck for the action redact on a type that takes it, else
// g itself.
func redacting(g Guardrail, action Action, threshold float64) Guardrail {
	if action != ActionRedact || !takesRedact(g) || g.Stage() != StagePre || (mutatesInput(g) && rewritesRequest(g)) {
		return g
	}
	return redactingCheck{Guardrail: g, threshold: threshold}
}

// redactingOrgCheck is redacting for an organization's check or a key
// policy's.
func redactingOrgCheck(g Guardrail, check *tenant.GuardrailCheck) Guardrail {
	if g == nil || check == nil {
		return g
	}
	return redacting(g, orgCheckAction(check, g), check.ConfidenceThreshold)
}

// mustRedact says whether the request may go on only with c's rewrite: c's
// action is redact on a type that takes it.
func mustRedact(c orgCheck) bool {
	return orgCheckAction(c.check, c.g) == ActionRedact && mutatesInput(c.g)
}

// redactsRequest says whether c's action is redact on a type that takes it.
func redactsRequest(c orgCheck) bool {
	return orgCheckAction(c.check, c.g) == ActionRedact && takesRedact(c.g)
}

// redactOrder is where the check name runs in a list in which a check
// redacts: before the others when it looks for whole values, so that it reads
// them before another check rewrites a part of one.
func redactOrder(name string) int {
	switch name {
	case "secret-detection":
		return 0
	case "pii-detection":
		return 1
	}
	return otherChecks
}

const otherChecks = 2 // the redactOrder of every other check

// valuesFirst is checks as they run: in the order given, or in redactOrder
// when one of them redacts.
func valuesFirst(checks []orgCheck) []orgCheck {
	if !slices.ContainsFunc(checks, redactsRequest) {
		return checks
	}
	checks = slices.Clone(checks)
	slices.SortStableFunc(checks, func(a, b orgCheck) int { return redactOrder(a.name) - redactOrder(b.name) })
	return checks
}

// valueRulesFirst is valuesFirst for the config file's rules on the request,
// under the key's policy p and the request's rp.
func valueRulesFirst(rules []resolvedRule, p *policy.Policy, rp policy.RequestPolicy) []resolvedRule {
	if !slices.ContainsFunc(rules, func(r resolvedRule) bool { return ruleRedacts(r, p, rp) }) {
		return rules
	}
	rules = slices.Clone(rules)
	slices.SortStableFunc(rules, func(a, b resolvedRule) int {
		return redactOrder(a.guardrail.Name()) - redactOrder(b.guardrail.Name())
	})
	return rules
}

func ruleRedacts(r resolvedRule, p *policy.Policy, rp policy.RequestPolicy) bool {
	action, _, skip := effectiveRule(r, p, rp)
	return !skip && r.mode != "async" && action == ActionRedact && takesRedact(r.guardrail)
}

// readsFirst says whether checks[i], which does not redact, runs before the
// checks after it that do, and not after them as other checks that only read.
func readsFirst(checks []orgCheck, i int) bool {
	return redactOrder(checks[i].name) < otherChecks && !rewritesRequest(checks[i].g) && slices.ContainsFunc(checks[i+1:], redactsRequest)
}

// recordWrittenRedactions records, once the checks' rewrites are in the body
// passed through to the provider, that a check whose action is redact
// redacted the request. A Monitor policy's check rewrites nothing.
func recordWrittenRedactions(rc *models.RequestContext) {
	for i := range rc.GuardrailResults {
		r := &rc.GuardrailResults[i]
		if r.Action != actionString(ActionRedact) || r.Mode == "monitor" || !strings.HasSuffix(r.Message, passThroughNote) {
			continue
		}
		r.Message, r.Outcome = strings.TrimSuffix(r.Message, passThroughNote), "redacted"
		if metadataActionRank("redacted") > metadataActionRank(rc.Metadata["guardrail_action"]) {
			rc.Metadata["guardrail_action"] = "redacted"
		}
	}
}

// redactionConfirmation is what confirmRedactions needs to know from before
// the checks ran: the checks on the request whose action is redact, and the
// messages of the body passed through to the provider as they read them.
type redactionConfirmation struct {
	checks []orgCheck
	read   []models.Message
}

// redactionsToConfirm is taken before the checks run, for a body passed
// through to the provider that also has a projection of its own
// (rc.SelectedGuardrailRequest, which may hold text the checks do not read
// in the body). It is empty when there is nothing to confirm, and the body
// is not read then.
func (p *GuardrailPlugin) redactionsToConfirm(ctx context.Context, rc *models.RequestContext, keyPolicy *policy.Policy, reqPolicy policy.RequestPolicy) redactionConfirmation {
	var c redactionConfirmation
	if rc.PassThrough == nil || rc.SelectedGuardrailRequest == nil {
		return c
	}
	if p.engine != nil && reqPolicy != policy.RequestPolicyDisabled {
		for _, rule := range valueRulesFirst(p.engine.preGuardrails, keyPolicy, reqPolicy) {
			if !ruleRedacts(rule, keyPolicy, reqPolicy) {
				continue
			}
			action, threshold, _ := effectiveRule(rule, keyPolicy, reqPolicy)
			c.checks = append(c.checks, orgCheck{name: rule.guardrail.Name(), g: redacting(rule.guardrail, action, threshold)})
		}
	}
	var org []orgCheck
	p.eachOrgCheck(rc, StagePre, func(name string, check *tenant.GuardrailCheck, g Guardrail) bool {
		if oc := (orgCheck{name: name, check: check, g: g}); mustRedact(oc) {
			org = append(org, oc)
		}
		return true
	})
	c.checks = append(c.checks, valuesFirst(org)...)
	if len(c.checks) > 0 {
		c.read = []models.Message{}
		if req := requestForChecks(ctx, rc); req != nil {
			c.read = append(c.read, req.Messages...)
		}
	}
	return c
}

// confirmRedactions says, once the checks' rewrites are in the body passed
// through to the provider, which check redacts text of the request that the
// checks did not read in that body and that is still in it, and why the
// request is then refused.
func (p *GuardrailPlugin) confirmRedactions(ctx context.Context, rc *models.RequestContext, c redactionConfirmation) (check string, err error) {
	if len(c.checks) == 0 {
		return "", nil
	}
	timeout := p.defaultTimeout
	if orgID := rc.Metadata["org_id"]; orgID != "" && p.tenantStore != nil {
		if cfg := p.orgSnapshotFor(rc, orgID).guardrailConfig(); cfg != nil && cfg.TimeoutMs > 0 {
			timeout = time.Duration(cfg.TimeoutMs) * time.Millisecond
		}
	}
	input := &CheckInput{Request: rc.SelectedGuardrailRequest}
	failed, err := p.unwrittenProjectionRewrite(ctx, rc, c.checks, input, c.read, timeout)
	return failed.name, err
}

type readMessagesContextKey struct{}

// withReadMessages keeps in ctx, for the key policies that redact
// (writeKeyPolicyRewrites), the messages of the body passed through to the
// provider as they are before any check runs: a policy runs on what the
// checks before it left of them.
func (p *GuardrailPlugin) withReadMessages(ctx context.Context, rc *models.RequestContext) context.Context {
	orgID, keyID, cfg := p.selectedConfig(rc)
	if cfg == nil || !keyPolicyWritesWire(rc, StagePre) {
		return ctx
	}
	redacts := func(entry resolvedKeyPolicy) bool {
		return !strings.EqualFold(entry.policy.Mode, "monitor") && slices.ContainsFunc(entry.checks, redactsRequest)
	}
	if !slices.ContainsFunc(p.keyPoliciesForInvocation(ctx, orgID, keyID, cfg).policies, redacts) {
		return ctx
	}
	req, _ := rc.PassThrough.ChatRequest(ctx)
	if req == nil {
		return ctx
	}
	return context.WithValue(ctx, readMessagesContextKey{}, append([]models.Message{}, req.Messages...))
}

// textNotIn is the texts of msgs a rewrite can change (messageTexts) that
// read does not hold, as words. Texts are compared without their white space,
// and each text of read stands for one of msgs.
func textNotIn(msgs, read []models.Message) string {
	held := map[string]int{}
	for _, m := range read {
		for _, text := range messageTexts(m) {
			held[strings.Join(strings.Fields(text), "")]++
		}
	}
	var words []string
	for _, m := range msgs {
		for _, text := range messageTexts(m) {
			fields := strings.Fields(text)
			if key := strings.Join(fields, ""); held[key] > 0 {
				held[key]--
				continue
			}
			words = append(words, fields...)
		}
	}
	return strings.Join(words, " ")
}
