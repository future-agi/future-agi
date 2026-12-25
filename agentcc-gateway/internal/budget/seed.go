package budget

import (
	"log/slog"
	"slices"
	"sort"
	"time"
)

// SeedHeldLevel reports the first of a call's levels that the start-up spend
// seed must have read before it can be checked: a level that
// blocks past its limit (hard), counts over a period that is unread and has a
// limit for the call, in total or for one of models. Until the seed succeeds
// such a level's counter starts from zero, so an exhausted budget would admit
// again. A soft (warn-only) level and a level the call is not held to are
// never reported. It reads configuration only, never spend.
func (t *Tracker) SeedHeldLevel(unread func(period string) bool, team string, users []string, keyName string, models []string, tags map[string]string) (level, key string, held bool) {
	holds := func(lb *levelBudget) bool {
		if lb == nil || !lb.hard || !unread(lb.period) {
			return false
		}
		if lb.limit > 0 {
			return true
		}
		for _, m := range models {
			if m != "" && lb.perModel[NodeModel(m)] > 0 {
				return true
			}
		}
		return false
	}
	if holds(t.org) {
		return "org", "org", true
	}
	if lb, ok := t.teams[team]; ok && team != "" && holds(lb) {
		return "team", team, true
	}
	for _, user := range distinctUsers(users) {
		if lb, ok := t.users[user]; ok && holds(lb) {
			return "user", user, true
		}
	}
	if lb, ok := t.keys[keyName]; ok && keyName != "" && holds(lb) {
		return "key", keyName, true
	}
	tagKeys := make([]string, 0, len(tags))
	for k, v := range tags {
		tagKeys = append(tagKeys, k+":"+v)
	}
	sort.Strings(tagKeys)
	for _, tag := range tagKeys {
		if lb, ok := t.tags[tag]; ok && holds(lb) {
			return "tag", tag, true
		}
	}
	return "", "", false
}

// SeedSpend sets the initial spend for a budget level so that counters
// survive gateway restarts. Called at startup with the control plane's
// spend summary, which is read for the node's default period: a level that
// counts over another period is not seeded (it counts from the start).
// A seed never lowers a counter: a level already in the current period keeps
// the larger of what it counted and the seed, in total and per model (both
// count real spend, the seed from the request logs).
// For a validated snapshot, use SeedSpendAt so a rollover cannot change the target window.
func (t *Tracker) SeedSpend(level, key string, totalSpend float64, modelSpend map[string]float64) {
	t.SeedSpendFor(t.defaultPeriod, level, key, totalSpend, modelSpend)
}

// OtherSeedPeriods lists the distinct periods, other than the default, that
// configured levels count over: each needs its own summary read to be seeded
// at start-up. It reads configuration only, in a fixed order.
func (t *Tracker) OtherSeedPeriods() []string {
	def := RefusalPeriod(t.defaultPeriod)
	return t.periods(func(lb *levelBudget) bool { return RefusalPeriod(lb.period) != def })
}

// BlockingPeriods lists the distinct periods of the levels that block past a
// limit, in total or for a model (SeedHeldLevel can report them).
func (t *Tracker) BlockingPeriods() []string {
	return t.periods(func(lb *levelBudget) bool {
		if !lb.hard || lb.limit > 0 {
			return lb.hard
		}
		for _, limit := range lb.perModel {
			if limit > 0 {
				return true
			}
		}
		return false
	})
}

// periods lists the distinct periods of the configured levels that want
// accepts, sorted.
func (t *Tracker) periods(want func(*levelBudget) bool) []string {
	var out []string
	add := func(lb *levelBudget) {
		if lb == nil || !want(lb) {
			return
		}
		if p := RefusalPeriod(lb.period); !slices.Contains(out, p) {
			out = append(out, p)
		}
	}
	add(t.org)
	for _, m := range []map[string]*levelBudget{t.teams, t.users, t.keys, t.tags} {
		for _, lb := range m {
			add(lb)
		}
	}
	slices.Sort(out)
	return out
}

// SeedSpendFor seeds a level from a summary read for period. A level that
// counts over another period is not seeded: wrong-period spend never seeds.
func (t *Tracker) SeedSpendFor(period, level, key string, totalSpend float64, modelSpend map[string]float64) {
	t.SeedSpendAt(level, key, period, time.Now().UTC(), totalSpend, modelSpend)
}

// SeedSpendAt restores only the validated window, even if a request has
// already advanced the counter to the next period.
func (t *Tracker) SeedSpendAt(level, key, period string, at time.Time, totalSpend float64, modelSpend map[string]float64) {
	lb := t.lookupLevel(level, key)
	if lb == nil || RefusalPeriod(lb.period) != RefusalPeriod(period) {
		return
	}
	modelSpend = byNodeModel(modelSpend)

	lb.counter.mu.Lock()
	if !lb.counter.startSeed(period, at) {
		lb.counter.mu.Unlock()
		return
	}
	// The local counter is the fallback view used while the shared ledger is
	// unreadable, so it is seeded exactly as it is without a ledger.
	lb.counter.doubts.Raise(&lb.counter.totalSpend, lb.counter.modelSpend, Spend{Total: totalSpend, Models: modelSpend}, 0)
	seeded := lb.counter.totalSpend
	lb.counter.mu.Unlock()

	if backend, ok := t.durable.(interface {
		SeedSpendFloorAt(string, string, string, string, time.Time, float64, map[string]float64) bool
	}); ok {
		if level == "org" {
			key = ""
		}
		// Logs include video costs already in the shared ledger. Seed a floor, not
		// a second additive balance, and never erase a live reservation/receipt.
		backend.SeedSpendFloorAt("", "global_"+level, key, period, at, totalSpend, modelSpend)
	}

	slog.Info("budget seeded", "level", level, "key", key, "spend", seeded)
}

// startSeed makes the counter count in the period of a seed at that time. It
// reports false when the counter is in a later one already. Caller must hold c.mu.
func (c *counter) startSeed(period string, at time.Time) bool {
	start := PeriodStart(period, at.UTC())
	if c.periodStart.After(start) {
		return false
	}
	if c.periodStart.Before(start) {
		c.periodStart = start
		c.totalSpend = 0
		c.modelSpend = make(map[string]float64)
		c.doubts = Doubts{}
	}
	if c.modelSpend == nil {
		c.modelSpend = make(map[string]float64)
	}
	return true
}
