package budget

import "time"

// A request log can wait here although the control plane has recorded it, when its
// answer to it never came. A budget is seeded with such logs to be safe. Once it is
// known which of them were recorded, what counts twice is taken back.

// Spend is an amount in total and by model.
type Spend struct {
	Total  float64
	Models map[string]float64
}

// Doubts are the logs in doubt that a counter was seeded with, by the number of the
// seed. They are under the counter's lock, and gone when its period ends.
type Doubts struct {
	total  *inDoubt
	models map[string]*inDoubt
}

// inDoubt is one number of a counter: the largest of what it would be without any
// log in doubt, and, for each seed that has some, with those of that seed. The
// number grows with each call, and all of these with it, so each is kept as how far
// it is below the number.
type inDoubt struct {
	sure  float64
	seeds map[uint64]*seedInDoubt
}

type seedInDoubt struct {
	below float64
	taken float64 // what is known to count twice, and was taken off
}

// Raise raises a counter to spend, as a seed does: with the seed's number when
// spend has logs in doubt, and 0 when it has none.
func (d *Doubts) Raise(total *float64, models map[string]float64, spend Spend, seed uint64) {
	d.total = d.total.raise(total, spend.Total, seed)
	for model, to := range spend.Models {
		now := models[model]
		noted := d.models[model].raise(&now, to, seed)
		models[model] = now
		if noted == nil {
			continue
		}
		if d.models == nil {
			d.models = map[string]*inDoubt{}
		}
		d.models[model] = noted
	}
}

func (d *inDoubt) raise(now *float64, to float64, seed uint64) *inDoubt {
	up := max(0, to-*now)
	*now = max(*now, to)
	if d == nil {
		if seed == 0 {
			return nil
		}
		d = &inDoubt{seeds: map[uint64]*seedInDoubt{}}
	}
	d.sure += up
	for _, s := range d.seeds {
		s.below += up
	}
	if seed == 0 {
		d.sure = min(d.sure, *now-to)
	} else {
		d.seeds[seed] = &seedInDoubt{below: *now - to}
	}
	return d
}

// Lower takes from a counter what is known to count twice in that seed. It never
// goes below what the counter would be without the logs in doubt, nor below what
// another seed raised it to. twice is all that is known so far, and last says that
// it is all there is.
func (d *Doubts) Lower(total *float64, models map[string]float64, seed uint64, twice Spend, last bool) {
	d.total = d.total.lower(total, seed, twice.Total, last)
	for model, noted := range d.models {
		now := models[model]
		if noted = noted.lower(&now, seed, twice.Models[model], last); noted == nil {
			delete(d.models, model)
		}
		models[model] = now
	}
}

func (d *inDoubt) lower(now *float64, seed uint64, twice float64, last bool) *inDoubt {
	if d == nil || d.seeds[seed] == nil {
		return d
	}
	s := d.seeds[seed]
	if twice > s.taken {
		s.below += twice - s.taken
		s.taken = twice
	}
	if last {
		d.sure = min(d.sure, s.below)
		delete(d.seeds, seed)
	}
	down := d.sure
	for _, s := range d.seeds {
		down = min(down, s.below)
	}
	*now -= down
	d.sure -= down
	for _, s := range d.seeds {
		s.below -= down
	}
	if len(d.seeds) == 0 {
		return nil
	}
	return d
}

// DoubtIn says when a seed puts logs in doubt into a shared counter that is there
// already.
type DoubtIn string

const (
	// DoubtInNew: never. A counter of the default period is only seeded when it is new.
	DoubtInNew DoubtIn = "new"
	// DoubtInBehind: when the counter has no more than what is certain. One that has
	// more has counted calls itself, and these can be among them.
	DoubtInBehind DoubtIn = "behind"
	// DoubtInAny: always, as a floor.
	DoubtInAny DoubtIn = "any"
)

// SharedDoubts is a shared ledger that takes logs in doubt and gives back what counts
// twice of them (redisstate.BudgetStore).
type SharedDoubts interface {
	SeedDoubt(org, level, key, period string, at time.Time, in DoubtIn, seed uint64, sure, all Spend) bool
	LowerDoubt(org, level, key, period string, at time.Time, seed uint64, twice Spend, last bool) bool
}

// SeedDoubt raises a level to the spend of a period with that of logs in doubt. sure
// is the spend without them; the seed with it comes after this one.
func (t *Tracker) SeedDoubt(seed uint64, period, level, key string, at time.Time, sure, all Spend) {
	lb := t.lookupLevel(level, key)
	if lb == nil || RefusalPeriod(lb.period) != RefusalPeriod(period) {
		return
	}
	lb.counter.mu.Lock()
	current := lb.counter.startSeed(period, at)
	if current {
		lb.counter.doubts.Raise(&lb.counter.totalSpend, lb.counter.modelSpend, all, seed)
	}
	lb.counter.mu.Unlock()
	if shared, ok := t.durable.(SharedDoubts); ok && current {
		shared.SeedDoubt("", "global_"+level, sharedKey(level, key), period, at, DoubtInAny, seed, sure, all)
	}
}

// sharedKey is a level's key as the shared ledger knows it.
func sharedKey(level, key string) string {
	if level == "org" {
		return ""
	}
	return key
}

// LowerDoubt takes from each level what counts twice there in that seed
// (Doubts.Lower).
func (t *Tracker) LowerDoubt(seed uint64, twice func(level, key string) Spend, last bool) {
	shared, _ := t.durable.(SharedDoubts)
	lower := func(level, key string, lb *levelBudget) {
		if lb == nil {
			return
		}
		c, much := &lb.counter, twice(level, key)
		c.mu.Lock()
		c.doubts.Lower(&c.totalSpend, c.modelSpend, seed, much, last)
		c.mu.Unlock()
		if shared != nil {
			shared.LowerDoubt("", "global_"+level, sharedKey(level, key), lb.period, time.Now().UTC(), seed, much, last)
		}
	}
	lower("org", "", t.org)
	for level, budgets := range map[string]map[string]*levelBudget{"team": t.teams, "user": t.users, "key": t.keys, "tag": t.tags} {
		for key, lb := range budgets {
			lower(level, key, lb)
		}
	}
}
