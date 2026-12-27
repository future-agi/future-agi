package guardrails

import (
	"cmp"
	"context"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Route is how a request is sent whose copy for the checks has the model that the caller
// asked for, also an alias. A check that decides about the model by computing alone asks
// its rule about these names too: it counts nothing, spends nothing and calls nobody, so
// the second question leaves no trace. What the asked name refuses is refused. A rule that
// names the routed model refuses the request too. A rule that refuses every model but those
// that it lists lets it pass, and the result says so (CheckResult.Unlisted).
type Route struct {
	Names   []string // as it is sent, and without the provider's own name in front
	Another bool     // routing chose another model, and not only another name of this one
}

// routeOf is the Route of read, the request as a rule reads it: a rule of the gateway's
// configuration, a check of the organization or one of a key's policy, on every route. It
// is empty where read has the name that is sent.
func routeOf(ctx context.Context, rc *models.RequestContext, read *models.ChatCompletionRequest) (route Route) {
	if read == nil || read == rc.Request || read.Model == "" {
		return Route{}
	}
	chosen := cmp.Or(rc.RoutedModel, rc.Model)
	sent := []string{chosen}
	if view, ok := rc.PassThrough.(interface{ ModelNames() (asked, sent string) }); ok {
		asked, toProvider := view.ModelNames()
		if read.Model != asked {
			return Route{} // a copy that was made for a key's policy, with the name that is sent
		}
		sent = append(sent, toProvider)
	} else if read.Model != rc.Model && read.Model != rc.RequestedModel {
		return Route{}
	}
	if body := requestForChecks(ctx, rc); body != nil {
		sent = append(sent, body.Model)
	}
	for _, name := range sent {
		if name == "" || name == read.Model {
			continue
		}
		for _, name := range []string{name, strings.TrimPrefix(name, rc.Provider+"/")} {
			if name != read.Model && !slices.Contains(route.Names, name) {
				route.Names = append(route.Names, name)
			}
		}
	}
	route.Another = chosen != read.Model && len(route.Names) > 0
	return route
}

const unlistedMessage = "The request goes on, because the rule allows the model that the caller asked for. The model that routing chose in its place is not among those that the rule allows."

// noteUnlisted writes into the request's log that the check name of rules let the request
// pass although it does not list the model that routing chose. It is a note and not a
// match: it counts as no trigger, and the caller's answer does not show it. Its mode is
// monitor whatever the rules' is, because a reader of the log takes every other mode for a
// check that acted on the request.
func noteUnlisted(rc *models.RequestContext, rules models.GuardrailResult, name string) {
	rules.Name, rules.Action, rules.Message = name, actionString(ActionLog), unlistedMessage
	rules.Mode, rules.Outcome, rules.LogOnly = "monitor", "logged", true
	if !slices.Contains(rc.GuardrailResults, rules) {
		rc.GuardrailResults = append(rc.GuardrailResults, rules)
	}
}

// noteAllUnlisted is noteUnlisted for each of checks whose outcome says so.
func noteAllUnlisted(rc *models.RequestContext, rules models.GuardrailResult, checks []orgCheck, outcomes []*CheckResult) {
	for i, cr := range outcomes {
		if cr != nil && cr.Unlisted {
			noteUnlisted(rc, rules, checks[i].name)
		}
	}
}
