package main

import (
	"maps"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// doubts are the seeds with the spend of logs in doubt: these wait here, and the
// control plane may have recorded them. Once it has all of them for certain, it
// shows how much of that spend counts twice:
//
//	what the seed counted + the logs that came in since - what is recorded now
//
// The logs count here by the names and at the cost that they are recorded with. So
// a call that a budget counts, and that is logged under another name or without a
// price, changes nothing.
type doubts struct {
	// shared is set when budgets are counted in Redis too. A counter there is raised to
	// a read that has every log, so an org stays open until there was one.
	shared bool

	mu    sync.Mutex
	last  uint64
	seeds map[uint64]*doubtfulSeed
	// watching is set while one of them has an org that is not settled.
	watching atomic.Bool
}

type doubtfulSeed struct {
	period string
	start  time.Time
	oneOrg bool // it is the seed of one org, not of all
	seeded bool // the budgets have it
	parted bool // doubts.cut has parted its logs, for the second read that runs now
	// lost are the logs that had been lost by then.
	lost lostLogs
	// orgs are those that are not settled, and twice is what is known to count
	// twice, by org.
	orgs  map[string]map[spendName]*nameInDoubt
	twice map[string]nameSpend
}

// spendName is what spend is counted under: the "org" as a whole, a "key", a
// "user" or a "model".
type spendName struct{ level, name string }

type nameSpend map[spendName]float64

// nameInDoubt is one name that logs in doubt have.
type nameInDoubt struct {
	seeded float64 // what the seed counted
	most   float64 // the most that can count twice of that
	since  float64 // the logs that came in since
	cut    float64 // and those of them that came in before the second read (doubts.cut)
}

func namesOf(o tenant.OrgSpendSummary) nameSpend {
	names := nameSpend{{level: "org"}: o.TotalSpend}
	for level, spends := range map[string]map[string]float64{"key": o.PerKey, "user": o.PerUser, "model": o.PerModel} {
		for name, spend := range spends {
			names[spendName{level, name}] = spend
		}
	}
	return names
}

// at is the spend that a budget counter counts: that of a level's key.
func (n nameSpend) at(level, key string) budgetpkg.Spend {
	spend := budgetpkg.Spend{Total: n[spendName{level, key}]}
	if level == "org" {
		spend.Models = map[string]float64{}
		for name, s := range n {
			if name.level == "model" {
				spend.Models[name.name] = s
			}
		}
	}
	return spend
}

// begin notes a seed with merged: what was recorded, the certain logs, and those in
// doubt. It returns its number.
func (d *doubts) begin(q spendQuery, start time.Time, recorded, merged *tenant.SpendSummary, doubt *logspool.Spend, lost lostLogs) uint64 {
	seed := &doubtfulSeed{period: q.period, start: start, oneOrg: q.org != "", lost: lost,
		orgs: map[string]map[spendName]*nameInDoubt{}, twice: map[string]nameSpend{}}
	for org, spend := range doubt.Orgs {
		had, has := namesOf(recorded.Orgs[org]), namesOf(merged.Orgs[org])
		names := map[spendName]*nameInDoubt{}
		for name, spend := range namesOf(*spend) {
			names[name] = &nameInDoubt{seeded: has[name], most: min(spend, had[name])}
		}
		seed.orgs[org] = names
	}
	d.mu.Lock()
	d.last++
	id := d.last
	if d.seeds == nil {
		d.seeds = map[uint64]*doubtfulSeed{}
	}
	d.seeds[id] = seed
	d.watching.Store(true)
	d.mu.Unlock()
	return id
}

// Watching and Logged make the log sender tell the spend of each log that comes in
// (logging.SpendWatcher).
func (d *doubts) Watching() bool { return d.watching.Load() }

func (d *doubts) Logged(l logspool.SpendLine) {
	if l.Cost <= 0 {
		return
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	for _, seed := range d.seeds {
		names := seed.orgs[l.Org]
		if names == nil || !l.In(seed.period, seed.start) {
			continue
		}
		for _, name := range []spendName{{level: "org"}, {"key", l.KeyID}, {"user", l.UserID}, {"model", l.Model}} {
			if n := names[name]; n != nil {
				n.since += l.Cost
			}
		}
	}
}

// open lists the orgs that are not settled in a period, by period.
func (d *doubts) open() map[string][]string {
	d.mu.Lock()
	defer d.mu.Unlock()
	open := map[string][]string{}
	for _, seed := range d.seeds {
		for org := range seed.orgs {
			if !slices.Contains(open[seed.period], org) {
				open[seed.period] = append(open[seed.period], org)
			}
		}
	}
	return open
}

// cut parts the logs that came in into those before now, which the second read
// has, and those after.
func (d *doubts) cut(period string) {
	d.each(period, func(_ uint64, seed *doubtfulSeed) {
		seed.parted = true
		for _, names := range seed.orgs {
			for _, n := range names {
				n.cut = n.since
			}
		}
	})
}

func (d *doubts) each(period string, do func(id uint64, seed *doubtfulSeed)) {
	d.mu.Lock()
	defer d.mu.Unlock()
	for id, seed := range d.seeds {
		if seed.period == period {
			do(id, seed)
		}
	}
}

// settle compares the seeds of a period with now, the second read, and returns
// those that something is known of. It leaves out the orgs that skip names. With
// held, now has no log that came in after the cut, so what counts twice is known;
// otherwise it can be more than what shows, unless that is all there can be. Of an org
// that lost logs since the seed nothing can be told, and it is in unknown.
func (d *doubts) settle(period string, now *tenant.SpendSummary, skip func(org string) bool, lost lostLogs, held bool) (ids []uint64, unknown []string) {
	start := logspool.SummaryPeriodStart(now, period, time.Now())
	d.each(period, func(id uint64, seed *doubtfulSeed) {
		if !seed.start.Equal(start) {
			clear(seed.orgs) // its counters began anew
			return
		}
		if !seed.parted {
			return // it is newer than this read
		}
		seed.parted = false
		for org, names := range seed.orgs {
			if skip(org) {
				continue
			}
			if !seed.lost.sameFor(org, lost) {
				if !slices.Contains(unknown, org) {
					unknown = append(unknown, org)
				}
				if seed.twice[org] == nil {
					seed.twice[org] = nameSpend{}
				}
				delete(seed.orgs, org)
				continue
			}
			recorded, twice := namesOf(now.Orgs[org]), nameSpend{}
			total := spendName{level: "org"}
			of := func(name spendName, most float64) float64 {
				n := names[name]
				return max(0, min(most, n.most, n.seeded+n.cut-recorded[name]))
			}
			twice[total] = of(total, names[total].most)
			for name := range names {
				if name != total {
					twice[name] = of(name, twice[total])
				}
			}
			seed.twice[org] = twice
			if held || names[total].since == names[total].cut || !d.shared && allTwice(names, twice) {
				delete(seed.orgs, org)
			}
		}
		ids = append(ids, id)
	})
	d.mu.Lock()
	defer d.mu.Unlock()
	open := false
	for _, seed := range d.seeds {
		open = open || len(seed.orgs) > 0
	}
	d.watching.Store(open)
	return ids, unknown
}

// allTwice reports whether all that can count twice is known to. More logs in the
// second read than those before the cut can only hide some of it.
func allTwice(names map[spendName]*nameInDoubt, twice nameSpend) bool {
	const rounding = 1e-9
	for name, n := range names {
		if twice[name] < n.most-rounding {
			return false
		}
	}
	return true
}

// addAfter adds the org's logs that came in after the cut to its recorded spend, until
// its seeds are settled.
func (d *doubts) addAfter(period, org string, spend *tenant.OrgSpendSummary) {
	after := nameSpend{}
	d.each(period, func(_ uint64, seed *doubtfulSeed) {
		if seed.parted {
			for name, n := range seed.orgs[org] {
				after[name] = max(after[name], n.since-n.cut)
			}
		}
	})
	added := func(level string, spends map[string]float64) map[string]float64 {
		spends = maps.Clone(spends)
		for name, more := range after {
			if name.level == level && more > 0 {
				if spends == nil {
					spends = map[string]float64{}
				}
				spends[name.name] += more
			}
		}
		return spends
	}
	spend.TotalSpend += after[spendName{level: "org"}]
	spend.PerKey, spend.PerUser, spend.PerModel = added("key", spend.PerKey), added("user", spend.PerUser), added("model", spend.PerModel)
}

// known is what is known to count twice of a seed, by org, and the orgs that are
// not settled. With seeded the budgets have the seed. One that is settled then is
// forgotten, but for those of all orgs: an org whose settings come late is seeded
// with its summary at any time.
func (d *doubts) known(id uint64, seeded bool) (twice map[string]nameSpend, open map[string]bool) {
	d.mu.Lock()
	defer d.mu.Unlock()
	twice, open = map[string]nameSpend{}, map[string]bool{}
	seed := d.seeds[id]
	if seed == nil {
		return twice, open
	}
	seed.seeded = seed.seeded || seeded
	for org, names := range seed.twice {
		twice[org] = names
	}
	for org := range seed.orgs {
		open[org] = true
	}
	if len(open) == 0 && seed.seeded && seed.oneOrg {
		delete(d.seeds, id)
	}
	return twice, open
}
