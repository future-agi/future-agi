package config

import (
	"fmt"
	"maps"
	"slices"
	"strings"
)

// aliasTargetModel is the model a routing target of model sends in place of
// model, or "" when it sends model itself: no model_override, or one that
// names model, bare or with the target provider's prefix. It is the server's
// noteRoutedModel rule, so "" is a target admission judges on model alone.
func aliasTargetModel(model string, t RoutingTargetConfig) string {
	o := t.ModelOverride
	if o == "" || o == model || t.Provider+"/"+o == model || o == t.Provider+"/"+model {
		return ""
	}
	return o
}

// validateAliasTargets is alias-target-guard's interim guard, fi-sec's release
// condition for model aliases until gateway failover judges the target it
// picks. Failover runs its own router.Select on the requested model and does
// not admit its first pick, so where a name's routes send different models
// it can dispatch, and book spend under, a model admission never judged.
// Config load (startup and /-/reload) refuses, rather than warns on:
//
//  1. an aliased name (a routing.targets entry whose model_override renames
//     the model) with more than one target whose sent models differ; a
//     target with no override sends the name itself. One target, or every
//     target carrying the same model_override, is allowed.
//  2. a model_map name that mixes a same-name route with a renaming target:
//     a name in model_map, or one a provider's models list names, resolves
//     through SelectExactModel and, when no target is available, falls back
//     to its same-name direct route, while failover selects over every
//     target. Such a name may not also have a renaming routing target.
//
// A conditional route's model_override is judged where it applies; the
// failover after it selects over the requested model's targets, which this
// guard holds to one sent model for an aliased name only.
func (c *Config) validateAliasTargets() error {
	for _, model := range slices.Sorted(maps.Keys(c.Routing.Targets)) {
		targets := c.Routing.Targets[model]
		sent := make([]string, len(targets))
		renamedTo := ""
		for i, t := range targets {
			sent[i] = aliasTargetModel(model, t)
			if renamedTo == "" && sent[i] != "" {
				renamedTo = sent[i]
			}
		}
		if renamedTo == "" {
			continue // no target renames the model: not an alias
		}
		for i := range sent {
			if sent[i] == sent[0] {
				continue
			}
			routes := make([]string, len(targets))
			for j, t := range targets {
				m := sent[j]
				if m == "" {
					m = model
				}
				routes[j] = fmt.Sprintf("%s -> %s", t.Provider, m)
			}
			return fmt.Errorf("routing.targets[%q]: alias-target-guard: aliased model %q has %d targets that send different models (%s); "+
				"gateway failover can dispatch a target the request was never judged on, so until that is fixed an aliased model "+
				"must have exactly one target or give every target the same model_override",
				model, model, len(targets), strings.Join(routes, ", "))
		}
		if providerID, ok := c.ModelMap[model]; ok {
			return fmt.Errorf("model_map[%q]: alias-target-guard: model_map sends %q to provider %q under its own name while routing.targets[%q] renames it to %q; "+
				"a model_map name may not mix same-name and model_override targets, since failover can then switch to a target the request was never judged on",
				model, model, providerID, model, renamedTo)
		}
		for _, providerID := range slices.Sorted(maps.Keys(c.Providers)) {
			if slices.Contains(c.Providers[providerID].Models, model) {
				return fmt.Errorf("routing.targets[%q]: alias-target-guard: provider %q lists it, a same-name route for %q, while a target renames it to %q; "+
					"a model_map name may not mix same-name and model_override targets, since failover can then switch to a target the request was never judged on",
					model, providerID, model, renamedTo)
			}
		}
	}
	return nil
}
