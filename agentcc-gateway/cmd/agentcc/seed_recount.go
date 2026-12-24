package main

import (
	"context"
	"log/slog"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/logspool"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The logs in question are sent, and the recorded spend is read again, first after
// recountFirst and then less and less often: every recountEvery while the control
// plane does not take them, and up to every recountSlowly when it did and the read
// did not settle all. The logs of later calls wait for the read, but no longer than
// recountHold, and those without a copy on the disk no longer than any log waits for
// its send (logging.LogFlusher.HoldNew).
const (
	recountFirst  = 5 * time.Second
	recountEvery  = 30 * time.Second
	recountSlowly = 10 * time.Minute
	recountHold   = time.Minute
)

// seededInDoubt is called when budgets have been seeded with a summary. When that
// has the spend of logs in doubt, they are corrected once the control plane has
// answered for these logs, or now if it has. org is the one that was seeded, "" for
// all of them.
func (s *spendSeeder) seededInDoubt(summary *tenant.SpendSummary, org string) {
	if summary.Sure == nil {
		return
	}
	s.correct(summary.Doubt, org, true)
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.recounting {
		s.recounting = true
		s.goBackground(s.recountUntilSettled)
	}
}

func (s *spendSeeder) recountUntilSettled() {
	for wait := s.recountFirst; ; {
		again := time.NewTimer(wait)
		select {
		case <-s.ctx.Done():
			again.Stop()
			return
		case <-again.C:
		}
		most := s.recountEvery
		if s.recount() {
			most = recountSlowly
		}
		wait = min(2*wait, most)
		s.mu.Lock()
		if len(s.waiting.doubts.open()) == 0 {
			s.recounting = false
			s.mu.Unlock()
			slog.Info("spend seed: the budgets are settled for the request logs that the control plane may have had already")
			return
		}
		s.mu.Unlock()
	}
}

// recount sends the logs in doubt, reads the recorded spend again, and takes from
// the budgets what counts twice there. It does so for each org that has none of
// these logs left, and reports whether there was one.
func (s *spendSeeder) recount() (read bool) {
	s.waiting.pause(s.ctx, true, true).resume() // sends them
	left, err := s.waiting.now(s.ctx)
	if err != nil {
		return false
	}
	for period, orgs := range s.waiting.doubts.open() {
		_, doubt := left.Parts("", period, logspool.PeriodStart(period, time.Now()))
		ready := 0
		for _, org := range orgs {
			if doubt.Orgs[org] == nil {
				ready++
			}
		}
		if ready > 0 {
			s.recountPeriod(period, orgs)
			read = true
		}
	}
	return read
}

func (s *spendSeeder) recountPeriod(period string, orgs []string) {
	doubts, sender := &s.waiting.doubts, s.waiting.sender
	only := ""
	if len(orgs) == 1 && !s.sharesNodeBudgets() {
		only = orgs[0]
	}
	release := func() bool { return true }
	if sender == nil {
		doubts.cut(period)
	} else {
		// What came in before the cut is recorded or waits when the spend is read,
		// and what comes in after it stays in the buffer.
		release = sync.OnceValue(sender.HoldNew(func() { doubts.cut(period) }))
		defer release()
	}
	tooLong := time.AfterFunc(s.recountHold, func() { release() })
	defer tooLong.Stop()
	if sender != nil && !sender.Flush() {
		return
	}
	ctx, cancel := context.WithTimeout(s.ctx, seedAttemptTimeout)
	defer cancel()
	reader := tenant.NewSpendReader(s.cfg.ControlPlane.URL, s.cfg.ControlPlane.AdminToken, period, only, nil)
	now, err := s.waiting.addTo(ctx, spendQuery{org: only, period: period, holds: func() bool { return true }, again: true,
		read: func(ctx context.Context) (*tenant.SpendSummary, error) { return reader.Read(ctx, s.waiting.recorded) }})
	held := tooLong.Stop() && release()
	if err != nil || now == nil || now.Period != period || !now.CurrentAt(time.Now()) {
		return
	}
	inDoubt := func(org string) bool {
		if only != "" && org != only {
			return true // it was seeded meanwhile, and is not in the answer
		}
		return now.Sure != nil && now.Orgs[org].TotalSpend != now.Sure.Orgs[org].TotalSpend
	}
	floors := s.sharedFloors(period, now, orgs, inDoubt, held)
	settled, unknown := doubts.settle(period, now, inDoubt, s.waiting.lost(), held)
	for _, id := range settled {
		s.correct(id, "", false)
	}
	s.floorShared(period, now, floors)
	if len(unknown) > 0 {
		slog.Warn("spend seed: request logs of these organizations were lost since the start, so nobody can tell which of those that the control plane may have had already count twice; what they added to the budgets stays until the next restart or the end of the budget period",
			"period", period, "orgs", len(unknown), "org_ids", unknown[:min(len(unknown), 10)])
	}
}

// correct takes from the budgets what is known to count twice of a seed: in memory,
// and in Redis for org, or for each when it is "".
func (s *spendSeeder) correct(seed uint64, org string, seeded bool) {
	only, now := org, time.Now().UTC()
	period, twice, open := s.waiting.doubts.known(seed, seeded)
	node := nameSpend{}
	for org, names := range twice {
		s.budgetPlugin.LowerDoubt(org, seed, names.at, !open[org])
		if s.redisBudgetStore != nil && (only == "" || org == only) {
			for name := range names {
				if name.level != "model" { // they are in the org's
					s.redisBudgetStore.LowerDoubt(org, name.level, budgetplugin.RedisLevelKey(name.name), period, now, seed, names.at(name.level, name.name), !open[org])
				}
			}
		}
		for name, spend := range names {
			node[name] += spend
		}
	}
	if s.tracker != nil {
		s.tracker.LowerDoubt(seed, node.at, len(open) == 0)
	}
}

// sharedFloors is what the counters in Redis have at least, by org: what is recorded
// now and the logs that came in meanwhile. When these were not all held, some of them
// can be recorded already, so they are left out.
func (s *spendSeeder) sharedFloors(period string, now *tenant.SpendSummary, orgs []string, inDoubt func(org string) bool, held bool) map[string]tenant.OrgSpendSummary {
	floors := map[string]tenant.OrgSpendSummary{}
	for _, orgID := range orgs {
		spend, ok := now.Orgs[orgID]
		if !ok || inDoubt(orgID) {
			continue
		}
		if held {
			s.waiting.doubts.addAfter(period, orgID, &spend)
		}
		floors[orgID] = spend
	}
	return floors
}

// floorShared raises the counters in Redis to floors. A log of another gateway that was
// in its memory when a counter was seeded is recorded by now.
func (s *spendSeeder) floorShared(period string, now *tenant.SpendSummary, floors map[string]tenant.OrgSpendSummary) {
	if s.redisBudgetStore == nil {
		return
	}
	for orgID, spend := range floors {
		budgets := orgBudgetsEnabled(s.tenantStore, orgID)
		if s.budgetPlugin.SeedsEveryOrgIn(period) && (s.tracker != nil || budgets) {
			seedRedisSpend(s.redisBudgetStore.SeedSpendFloor, period, orgID, spend)
		} else if budgets {
			s.budgetPlugin.SeedOrgFromSummary(orgID, &tenant.SpendSummary{Period: now.Period, PeriodStart: now.PeriodStart,
				Orgs: map[string]tenant.OrgSpendSummary{orgID: spend}})
		}
	}
	if s.sharesNodeBudgets() && now.Sure == nil {
		seedNodeTracker(s.tracker, period, now)
	}
}

// sharesNodeBudgets reports whether the node's own budgets are counted in Redis too
// (buildBudgetPlugin).
func (s *spendSeeder) sharesNodeBudgets() bool {
	return s.tracker != nil && s.redisBudgetStore != nil && s.cfg.Video.Enabled
}
