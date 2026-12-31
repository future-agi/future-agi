package guardrails

import (
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The action redact promises that what the check matches does not reach the
// provider. A check whose action it is runs as a check that rewrites the
// request, as one with a remediation in its config does: on a copy of the
// messages, before the checks that only read, with its rewrite written into
// the request the provider gets (needsRewrite in guardrail.go, enforced by
// runCheckToEnforce in plugin.go). When the rewrite is not made (the check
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
