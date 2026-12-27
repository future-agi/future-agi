package server

import (
	"regexp"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/modeldb/orgdb"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The models here got a price in the bundled list in December 2026. A gateway whose
// fetched list has none for them passed over them until then, since auto had nothing to
// compare them by. Most of them cost more than what auto chose before, so an
// organization that has not named its candidates keeps the choice it had: auto takes one
// of these only when
//   - routing.auto.candidates names it,
//   - the organization or the config sets a price for it,
//   - the fetched list prices it, as it did before for whoever reads such a list, or
//   - no other model fits the request (routing.AutoCandidate.OnlyAlone).
//
// A call that asks for the model by name, its cost and its budget are not touched. The
// names stand here and not in the price list, because a fetched list replaces its rows.

// newestModels are new under every provider. The names are as newestModelName
// returns them.
var newestModels = nameSet(`
	claude-opus-5-6 claude-sonnet-5-6
	gpt-6-3-astra gpt-6-3-astra-healthcare gpt-6-3-astra-law
	gpt-6-2-astra-healthcare gpt-6-2-astra-law gpt-6-2-cyber gpt-6-2-sol-healthcare
	gpt-6-1-sol-healthcare gpt-6-1-terra-healthcare
	gpt-6-astra-healthcare gpt-6-astra-law gpt-6-cyber gpt-6-luna-healthcare gpt-6-rosalind
	gpt-daybreak-blue-6-luna gpt-daybreak-blue-6-sol
	gemini-helium gemini-4-helium gemini-helium-cyber-permissive
	gemini-4-carbon-cyber-permissive gemini-4-neon-cyber-permissive
	mistral-5-flash mistral-5-0-flash mistral-5-nano mistral-5-0-nano glm-5-latest-short zai-glm-5-4
	deepseek-v4-1-flash-1017-maas ergo-1-0 hydra-1-flash muse-ember-1-0 muse-ember-1-1
`)

// newestNames are new under exactly this name, or at exactly this provider; under others
// the model had a price, and auto could choose it.
var newestNames = nameSet(`
	ca.amazon.nova-lite-v1:0
	ca.anthropic.claude-haiku-5-5 in.anthropic.claude-haiku-5-5 in.anthropic.claude-haiku-4-5-20251001-v1:0
	in.anthropic.claude-opus-5 in.anthropic.claude-sonnet-5 ca.anthropic.claude-sonnet-5-5
	eu.anthropic.claude-fable-5-2 global.anthropic.claude-fable-5-2 us.anthropic.claude-fable-5-2
	us-gov.anthropic.claude-fable-5-2 claude-fable-5-2@default
	eu.anthropic.claude-mythos-5-2 global.anthropic.claude-mythos-5-2 us.anthropic.claude-mythos-5-2
	us-gov.anthropic.claude-mythos-5-2
	us-gov.openai.gpt-5.4 in.openai.gpt-5.6-luna us-gov.openai.gpt-5.6-luna
	in.openai.gpt-5.6-terra us-gov.openai.gpt-5.6-terra
	global.openai.gpt-5.6-cyber us.openai.gpt-5.6-cyber us-gov.openai.gpt-5.6-cyber
	global.openai.gpt-6.1-terra us.openai.gpt-6.1-terra
	global.openai.gpt-6.2-astra us.openai.gpt-6.2-astra global.openai.gpt-6.2-sol us.openai.gpt-6.2-sol
	deepseek-v4-1-flash-1017
	us.openai.gpt-daybreak-blue-5.6-sol global.openai.gpt-daybreak-blue-5.6-sol
	minimax/minimax-m2.7 minimax/minimax-m3.1-flash
`)

func nameSet(names string) map[string]bool {
	set := map[string]bool{}
	for _, name := range strings.Fields(names) {
		set[name] = true
	}
	return set
}

var (
	bedrockScope = regexp.MustCompile(`^(?:(?:global|us-gov|us|eu|apac|au|jp|in|ca)\.)?(?:anthropic|openai|amazon)\.`)
	versionDot   = regexp.MustCompile(`([0-9])\.([0-9])`)
	releaseDate  = regexp.MustCompile(`(?:@.*|-20[0-9]{6}|-20[0-9]{2}-[0-9]{2}-[0-9]{2})$`)
)

// newestModelName is a model's name without what a provider puts around it: the
// provider's or vendor's prefix, Bedrock's region and vendor, a dot in the version
// and a release date.
func newestModelName(name string) string {
	name = bedrockScope.ReplaceAllString(name, "")
	return releaseDate.ReplaceAllString(versionDot.ReplaceAllString(name, "$1-$2"), "")
}

// autoOnlyWhenNamed reports whether auto passes over model at providerID, as long as
// it has another, for an organization that has not named its candidates. A model of the
// managed catalog has its price there and is a candidate like the others.
func (h *Handlers) autoOnlyWhenNamed(orgCfg *tenant.OrgConfig, providerID, model string) bool {
	name := strings.ToLower(model[strings.LastIndexByte(model, '/')+1:])
	if !newestNames[name] && !newestNames[providerID+"/"+name] && !newestModels[newestModelName(name)] {
		return false
	}
	if _, listed := h.catalog.Load().Get(providerID, model); listed {
		return false
	}
	if db := h.ModelDB(); db.PriceSetInConfig(providerID, model) || db.PricedByFetchedList(providerID, model) {
		return false
	}
	if orgCfg == nil {
		return true
	}
	byok := orgHasCredentials(orgCfg, providerID) || !h.registry.IsManaged(providerID)
	own, _ := orgdb.Info(orgCfg, providerID, model, nil, byok)
	return own == nil || !own.Pricing.HasPricing()
}
