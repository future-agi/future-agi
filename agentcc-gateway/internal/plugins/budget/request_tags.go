package budget

import (
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// levelTag counts the requests that carry a tag as metadata "tag:<name>", the
// only form a tag budget knew at first. Budgets from then are held to this
// counter alone, so an update refuses nothing that was served before it.
//
// LevelRequestTag counts every request that carries the tag, in any form. It
// is counted for each tag budget, and a budget is held to it as well once it
// was saved since (tenant.BudgetLevelConfig.HoldsRequestTags). It is a counter
// only: a refusal names the budget "tag '<key>'" from either of them.
const (
	levelTag        = "tag"
	LevelRequestTag = "request_tag"
)

// RequestTagKeys are the tags a request carries as budget keys, sorted and each
// once: those of x-agentcc-tags (and providerOptions.gateway.tags) as they are,
// the caller's own metadata as "name:value", which is how Logs shows both, and
// metadata named "tag:<name>", the caller's or the key's, as "<name>:value".
func RequestTagKeys(rc *models.RequestContext) []string {
	keys := append(append([]string(nil), rc.Agent.Tags...), rc.SettledTags...)
	for _, name := range rc.CustomMetadataKeys {
		if value, ok := rc.Metadata[name]; ok && value != "" {
			keys = append(keys, name+":"+value)
		}
	}
	for name, value := range rc.Metadata {
		if tag, ok := strings.CutPrefix(strings.TrimPrefix(name, "key_"), "tag:"); ok && tag != "" {
			keys = append(keys, tag+":"+value)
		}
	}
	slices.Sort(keys)
	return slices.Compact(keys)
}
