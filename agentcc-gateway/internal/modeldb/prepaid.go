package modeldb

import (
	"math"
	"slices"
)

// ForPrepaidKeys is db for a call on the organization's own provider that a key
// with its own prepaid balance pays for. Such a key goes on paying what it was
// sold at, where the price list has a more exact price today:
//
//   - a model with an entry under its own name has that price at every provider,
//     and a provider's own entry prices only the others;
//   - an entry under the prefix that the list has for a preset provider, as
//     "vertex_ai/" for "vertex", gives its usual price also for a long prompt;
//   - of the prices for a long prompt, those above 100,000 and 200,000 tokens and
//     those of a table of ranges count;
//   - a cache write that lives an hour keeps the model's one-hour price in a long
//     prompt, where the list states no other for it.
func (db *ModelDB) ForPrepaidKeys() *ModelDB {
	if db == nil || db.prepaid {
		return db
	}
	prepaid := *db
	prepaid.prepaid = true
	prepaid.own = db.own.ForPrepaidKeys()
	return &prepaid
}

// prepaidTiers are the tiers of p that count for a prepaid key. One that states a price
// for cache writes and none for those of an hour has the model's own one-hour price.
func prepaidTiers(p PricingInfo) []promptTier {
	tiers := slices.DeleteFunc(slices.Clone(p.tiers), func(t promptTier) bool {
		return math.IsInf(t.Range[1], 1) && t.Range[0] != 100_000 && t.Range[0] != 200_000
	})
	for i, t := range tiers {
		if t.Write != nil && t.HourWrite == nil {
			tiers[i].HourWrite = p.hourWriteRate
		}
	}
	return tiers
}
