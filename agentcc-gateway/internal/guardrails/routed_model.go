package guardrails

import (
	"context"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// RoutedModelCheck is a check on the request that decides about the model by computing
// alone. It counts nothing, spends nothing and calls nobody, so it can be asked about a
// second name of the model without a trace.
type RoutedModelCheck interface {
	Guardrail
	// CheckRouted is Check for a request that is sent under one of the names routed, in
	// place of the model that it asks for. What Check refuses is refused. A rule that
	// names the routed model refuses the request too. A rule that refuses every model but
	// those that it lists lets it pass, and the result says so (CheckResult.Unlisted).
	CheckRouted(ctx context.Context, input *CheckInput, routed []string) *CheckResult
}

// routedCheck asks a check of a key's policy about the names that routing chose too.
type routedCheck struct {
	RoutedModelCheck
	routed []string
}

func (g routedCheck) Check(ctx context.Context, input *CheckInput) *CheckResult {
	return g.CheckRouted(ctx, input, g.routed)
}

// routedNames is what the request is sent as when a key's policy reads another name: on
// /v1/responses its copy has the model that the caller asked for, also an alias. The
// name is given as it is sent and without the provider's own name in front.
func routedNames(ctx context.Context, rc *models.RequestContext) []string {
	if rc.EndpointType != "responses" {
		return nil
	}
	sent := []string{rc.RoutedModel}
	if body := requestForChecks(ctx, rc); body != nil {
		sent = append(sent, body.Model)
	}
	var names []string
	for _, name := range sent {
		if name == "" || name == rc.Model {
			continue
		}
		for _, name := range []string{name, strings.TrimPrefix(name, rc.Provider+"/")} {
			if name != rc.Model && !slices.Contains(names, name) {
				names = append(names, name)
			}
		}
	}
	return names
}

const unlistedMessage = "The request goes on, because the rule allows the model that the caller asked for. The model that routing chose in its place is not among those that the rule allows."

// noteUnlisted writes into the request's log which checks of pol let a request pass
// although they do not list the model that routing chose. It is a note and not a match:
// it counts as no trigger, and the caller's answer does not show it. Its mode is
// monitor whatever the policy's is, because a reader of the log takes every other mode
// for a check that acted on the request.
func noteUnlisted(rc *models.RequestContext, pol *tenant.KeyGuardrailPolicy, checks []orgCheck, outcomes []*CheckResult) {
	if rc.RoutedModel == "" {
		return // the same model, under the name that its provider has for it
	}
	for i, cr := range outcomes {
		if cr == nil || !cr.Unlisted {
			continue
		}
		note := models.GuardrailResult{
			Name: checks[i].name, Action: actionString(ActionLog), Message: unlistedMessage,
			PolicyID: pol.ID, PolicyName: pol.Name, PolicyScope: "key", Mode: "monitor", Outcome: "logged", LogOnly: true,
		}
		if !slices.Contains(rc.GuardrailResults, note) {
			rc.GuardrailResults = append(rc.GuardrailResults, note)
		}
	}
}
