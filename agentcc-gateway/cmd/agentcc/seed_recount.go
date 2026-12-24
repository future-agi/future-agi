package main

import (
	"log/slog"
	"sync"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// recountEvery is the wait before the recorded spend is read again. recountSettle
// is how long a call has to hand in its log after it was counted. The logs of later
// calls wait for the read, but no longer than recountHold.
const (
	recountEvery  = pauseTurn
	recountSettle = 2 * time.Second
	recountHold   = 15 * time.Second
)

// countedTwice is called when budgets were seeded with logs that the control plane
// may have recorded already (tenant.SpendSummary.Sure). They are corrected once it
// has answered for these logs.
func (s *spendSeeder) countedTwice() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.doubts++
	if !s.recounting {
		s.recounting = true
		s.goBackground(s.recountUntilSure)
	}
}

// recountUntilSure tries until the budgets are corrected and none was seeded so
// since the try began.
func (s *spendSeeder) recountUntilSure() {
	again := time.NewTicker(s.recountEvery)
	defer again.Stop()
	for {
		select {
		case <-s.ctx.Done():
			return
		case <-again.C:
		}
		s.mu.Lock()
		doubts := s.doubts
		s.mu.Unlock()
		if !s.recount() {
			continue
		}
		s.mu.Lock()
		if s.doubts == doubts {
			s.recounting = false
			s.mu.Unlock()
			slog.Info("spend seed: the control plane has answered for the request logs that it may have had already; the recorded spend was read again, and none of them counts twice")
			return
		}
		s.mu.Unlock()
	}
}

// recount notes the counters, reads the recorded spend of each period again and
// lowers each counter by what it was above that when it was noted. So a call that is
// counted meanwhile stays counted. For that the read must have the calls that were
// counted before the note and no later ones: the logs of the first leave the buffer
// before it, and those of the others stay there. It reports false when that cannot
// be done now.
func (s *spendSeeder) recount() bool {
	resume, sure := s.waiting.pause(s.ctx, true) // sends the logs in question
	resume()
	if !sure {
		return false
	}
	notes, later, done := s.budgetPlugin.NoteSpend()
	s.waiting.sender.Hold(later)
	release := sync.OnceFunc(func() { s.waiting.sender.Hold(nil); done() })
	defer release()
	defer time.AfterFunc(recountHold, release).Stop() // a slow read then lowers less
	select {
	case <-s.ctx.Done():
		return false
	case <-time.After(s.recountSettle):
	}
	if !s.waiting.sender.Flush() {
		return false
	}
	for _, period := range s.budgetPlugin.CountedPeriods() {
		summary, err := s.fetch(period)
		if err != nil || summary == nil || summary.Sure != nil || !summary.CurrentAt(time.Now()) {
			return false
		}
		lowerSpend(notes, summary)
		// Redis was seeded without the logs in question, so it can lack some.
		seedSummary(s.cfg, s.tenantStore, s.budgetPlugin, s.tracker, nil, period, summary)
		if s.redisBudgetStore != nil && s.budgetPlugin.SeedsEveryOrgIn(period) {
			for orgID, spend := range summary.Orgs {
				if s.tracker != nil || orgBudgetsEnabled(s.tenantStore, orgID) {
					seedRedisSpend(s.redisBudgetStore.SeedSpendFloor, period, orgID, spend)
				}
			}
		}
	}
	return true
}

// lowerSpend lowers the noted counters to a summary of the recorded spend. A level
// that the summary does not name stays as it is.
func lowerSpend(notes map[string][]budgetpkg.SpendNote, summary *tenant.SpendSummary) {
	start := budgetpkg.PeriodStart(summary.Period, time.Now().UTC())
	for orgID, counters := range notes {
		spend, ok := summary.Orgs[orgID]
		if orgID == "" {
			spend, ok = nodeSpend(summary), true
		}
		if !ok {
			continue
		}
		levels := spendLevels(spend)
		for _, note := range counters {
			if note.Level == "org" {
				note.LowerTo(start, spend.TotalSpend, spend.PerModel)
			} else if s, ok := levels[note.Level][note.Key]; ok {
				note.LowerTo(start, s, nil)
			}
		}
	}
}
