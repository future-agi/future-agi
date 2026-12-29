package budget

import (
	"sort"
	"time"
)

// GlobalBudgetBackend shares global counters between ordinary responses and
// durable video reservations/settlement. The no-backend tracker remains local.
type GlobalBudgetBackend interface {
	GetSpend(org, level, key, period string) (float64, map[string]float64, bool)
	RecordSpend(org, level, key, period, model string, cost float64) (float64, bool)
}

// LateSpendBackend is an optional extension of GlobalBudgetBackend for the call id, which
// waited for its cost: it counts once, whichever gateways book it and however often.
type LateSpendBackend interface {
	RecordLateSpend(id, org, level, key, period, model string, cost float64) (ok bool)
}

// GlobalBudgetHoldBackend is an optional extension of GlobalBudgetBackend that
// coordinates atomic cross-replica pre-flight budget holds with bounded TTLs.
type GlobalBudgetHoldBackend interface {
	ReserveHold(org, level, key, period, model, holdID string, amount, limit, modelLimit float64, ttl time.Duration, admitLone bool, modelAliases ...string) (total float64, allowed, ok bool)
	ReleaseHold(org, level, key, period, model, holdID string) bool
}

// SpendLevel names one budget counter of an organization in the shared ledger.
type SpendLevel struct{ Level, Key, Period string }

// SpendReading is what the shared ledger answered for one SpendLevel. OK is
// false when it did not answer, and the spend is then unknown, not zero.
type SpendReading struct {
	Total    float64
	PerModel map[string]float64
	OK       bool
}

// SetGlobalBudgetBackend is startup-only, before requests or workers start.
func (t *Tracker) SetGlobalBudgetBackend(r GlobalBudgetBackend) { t.durable = r }

// spend returns a level's spend for checks. Without a shared ledger it is the
// pod-local counter, as before the ledger existed. With one attached and
// readable, it is the larger of the ledger and the pod-local counter, per
// total and per model: the ledger holds every replica's ordinary spend and
// every durable video reservation and settlement, and the local counter holds
// everything this replica recorded, including writes the ledger refused (a
// noeviction Redis at its memory cap refuses them while reads still answer).
// If the ledger read fails, the pod-local counter is used and unavailable
// reports the fallback, as tenant budgets do. The ledger is read before the
// level lock is taken, so a slow Redis round trip never blocks other requests
// on the same level.
func (t *Tracker) spend(lb *levelBudget, level, key string, now time.Time) (total float64, perModel map[string]float64, unavailable bool) {
	var shared float64
	var sharedModels map[string]float64
	ok := false
	if t.durable != nil {
		if level == "org" {
			key = ""
		}
		shared, sharedModels, ok = t.durable.GetSpend("", "global_"+level, key, lb.period)
	}
	lb.counter.mu.Lock()
	defer lb.counter.mu.Unlock()
	lb.counter.maybeReset(lb.period, now)
	perModel = make(map[string]float64, len(lb.counter.modelSpend)+len(sharedModels))
	for m, v := range lb.counter.modelSpend {
		perModel[m] = v
	}
	total = lb.counter.totalSpend
	if !ok {
		return total, perModel, t.durable != nil
	}
	for m, v := range sharedModels {
		if v > perModel[m] {
			perModel[m] = v
		}
	}
	if shared > total {
		total = shared
	}
	return total, perModel, false
}

// effectiveSpend returns a level's recorded spend PLUS active in-flight holds.
func (t *Tracker) effectiveSpend(lb *levelBudget, level, key string, now time.Time) (total float64, perModel map[string]float64, unavailable bool) {
	var shared float64
	var sharedModels map[string]float64
	ok := false
	if t.durable != nil {
		if level == "org" {
			key = ""
		}
		shared, sharedModels, ok = t.durable.GetSpend("", "global_"+level, key, lb.period)
	}
	return t.effectiveSpendFromSnapshot(lb, shared, sharedModels, ok, now)
}

func (t *Tracker) effectiveSpendFromSnapshot(lb *levelBudget, shared float64, sharedModels map[string]float64, sharedOK bool, now time.Time) (total float64, perModel map[string]float64, unavailable bool) {
	lb.counter.mu.Lock()
	defer lb.counter.mu.Unlock()
	lb.counter.maybeReset(lb.period, now)
	perModel = make(map[string]float64, len(lb.counter.modelSpend)+len(sharedModels)+len(lb.counter.heldModel))
	for m, v := range lb.counter.modelSpend {
		perModel[m] = v
	}
	total = lb.counter.totalSpend
	if sharedOK {
		for m, v := range sharedModels {
			// An older gateway keeps some spend under a longer name. The larger
			// amount counts: a sum would count spend seeded from the logs twice.
			if m = NodeModel(m); v > perModel[m] {
				perModel[m] = v
			}
		}
		if shared > total {
			total = shared
		}
	}
	// Add pod-local in-flight pre-flight holds on top of recorded spend.
	total += lb.counter.heldTotal
	for m, h := range lb.counter.heldModel {
		perModel[m] += h
	}
	return total, perModel, t.durable != nil && !sharedOK
}

type VideoScope struct {
	Level, Key, Period string
	Limit, ModelLimit  float64
}

// VideoScopes reserves global video exposure against each level's configured
// ceiling. The shared ledger already holds ordinary spend from every replica,
// and durable CheckAndRecordSpend checks that total and concurrent video
// reservations atomically, so the pod-local counter is not subtracted again.
// Settlement uses the persisted scope, not a later request identity or a
// configuration lookup.
func (t *Tracker) VideoScopes(team, user, key, model string, tags map[string]string) []VideoScope {
	out := []VideoScope{}
	add := func(level, key string, lb *levelBudget) {
		if lb == nil {
			return
		}
		s := VideoScope{Level: level, Key: key, Period: lb.period}
		if lb.hard {
			if lb.limit > 0 {
				s.Limit = lb.limit
			}
			if n := lb.perModel[NodeModel(model)]; n > 0 {
				s.ModelLimit = n
			}
		}
		out = append(out, s)
	}
	add("org", "", t.org)
	if team != "" {
		add("team", team, t.teams[team])
	}
	if user != "" {
		add("user", user, t.users[user])
	}
	if key != "" {
		add("key", key, t.keys[key])
	}
	names := make([]string, 0, len(tags))
	for k, v := range tags {
		names = append(names, k+":"+v)
	}
	sort.Strings(names)
	for _, name := range names {
		add("tag", name, t.tags[name])
	}
	return out
}
