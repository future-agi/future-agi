package main

import (
	"errors"
	"log/slog"
	"maps"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// errSpendOfAnotherPeriod is a spend summary for another day, week or month
// than the gateway's current one, as when the period ended during the read.
var errSpendOfAnotherPeriod = errors.New("spend sync: the summary is not for the current period")

// lateOrgConfigWindow is how long the start-up seed waits for the config of an
// org that has recorded spend, at the least: it also waits until the control
// plane's full list of configs is loaded. lateOrgConfigPoll is how often it
// looks for one, and for the periods that budgets count over.
const (
	lateOrgConfigWindow = 2 * time.Minute
	lateOrgConfigPoll   = 250 * time.Millisecond
)

// lateOrg is an org with recorded spend whose config had not arrived when that
// was seeded: its spend by period, and when to stop waiting for the config.
type lateOrg struct {
	spend map[string]*tenant.SpendSummary
	until time.Time
}

// keepLooking looks until the seed is over or its shutdown comes. A read can
// fail for hours: after the time in which the configs arrive it looks less often.
func (s *spendSeeder) keepLooking() {
	poll := time.NewTicker(lateOrgConfigPoll)
	defer poll.Stop()
	often := time.NewTimer(lateOrgConfigWindow)
	defer often.Stop()
	for {
		select {
		case <-s.ctx.Done():
			return
		case <-often.C:
			poll.Reset(seedFirstBackoff)
		case <-poll.C:
			if _, over := s.look(); over {
				return
			}
		}
	}
}

// look goes through the settings as they are now. It starts the read of each
// period that a budget counts over and that is not read yet, seeds the orgs whose
// config has arrived, and ends the seed when nothing is left to wait for. A
// config can arrive at any time, so the seed does not end, and the periods it did
// not read stay held, before the control plane's full list of them is loaded.
// tried has a channel for each read it started, closed after the first try.
func (s *spendSeeder) look() (tried []<-chan struct{}, over bool) {
	// Asked first: once it is true, the look below sees every org.
	all := s.tenantStore.OrgConfigsLoaded()
	unread := s.budgetPlugin.UnreadSeedPeriods()
	for _, period := range unread {
		if !s.reading[period] {
			s.reading[period] = true
			tried = append(tried, s.readOtherPeriod(period))
		}
	}
	s.seedLateOrgs(all)

	s.mu.Lock()
	defer s.mu.Unlock()
	if !all || len(unread) > 0 || len(s.late) > 0 {
		return tried, false
	}
	s.ended = true
	s.budgetPlugin.MarkSpendSeeded()
	return tried, true
}

// readOtherPeriod reads and seeds a period in the background, as run does the
// default one. The channel is closed after the first try.
func (s *spendSeeder) readOtherPeriod(period string) <-chan struct{} {
	tried := make(chan struct{})
	l := newSeedRetryLog(time.Now)
	l.about(period, true, s.budgetPlugin)
	s.goBackground(func() { s.alarm(l) })
	s.goBackground(func() {
		err := s.seedPeriod(1, l)
		retry := err != nil && !s.stopped()
		if retry {
			s.failed(l, 1, seedFirstBackoff, err)
		}
		close(tried)
		if retry {
			s.retrySeedSummary(seedFirstBackoff, 2, l)
		}
	})
	return tried
}

// periodSeeded ends the hold of the budgets of a period, whose summary was just
// seeded, but for the late orgs.
func (s *spendSeeder) periodSeeded(period string, summary *tenant.SpendSummary, late []string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.ended {
		return // each org's spend was read on its own meanwhile
	}
	for _, orgID := range late {
		org := s.late[orgID]
		if org == nil {
			org = &lateOrg{spend: map[string]*tenant.SpendSummary{}}
			s.late[orgID] = org
			s.budgetPlugin.HoldLateOrg(orgID)
		}
		org.spend[period], org.until = summary, time.Now().Add(lateOrgConfigWindow)
	}
	s.budgetPlugin.SpendSeedRead("", period)
}

// orgNotSeededWarning is logged once for each org in the spend summary that the
// seed did not seed: its org id, the budget levels left unseeded and the reason.
const orgNotSeededWarning = "budget seed: an organization in the spend summary was not seeded at these budget levels"

const (
	notSeededNoSettings = "its settings did not arrive within the seed window"
	notSeededBudgetsOff = "its settings do not enable budgets"
)

// seedLateOrgs seeds each late org whose config has arrived, in each period it
// was late for, and ends its hold: with the node's budgets on every such org,
// otherwise each whose config enables budgets. A seed never lowers a counter
// and never adds to one, so a level seeded before, or counted since, is neither
// lowered nor counted twice. An org without a config is given up when its time is
// over, and all says that every org's config is loaded. It logs
// orgNotSeededWarning for each org it did not seed.
func (s *spendSeeder) seedLateOrgs(all bool) {
	// The seeding itself writes to Redis, so it runs without the lock: the
	// periods being read must not wait for it.
	ready := map[string]map[string]*tenant.SpendSummary{}
	s.mu.Lock()
	for orgID, org := range s.late {
		if s.tenantStore.Get(orgID) != nil || all && !time.Now().Before(org.until) {
			ready[orgID] = maps.Clone(org.spend)
		}
	}
	s.mu.Unlock()
	for orgID, spend := range ready {
		reason := ""
		switch {
		case s.tenantStore.Get(orgID) == nil:
			reason = notSeededNoSettings
		case s.tracker == nil && !orgBudgetsEnabled(s.tenantStore, orgID):
			reason = notSeededBudgetsOff
		default:
			for period, summary := range spend {
				// Not when the period has ended since: it starts from zero.
				if summary.CurrentAt(time.Now()) {
					seedOrgSpend(s.budgetPlugin, s.redisBudgetStore, period, orgID, summary)
					if summary.Sure != nil {
						s.countedTwice() // it may have been corrected before this
					}
				}
			}
		}
		if s.lateOrgDone(orgID, spend) && reason != "" {
			// With the node's budgets on, the org level is seeded without a config.
			levels := "org,key,user,team,tag"
			if s.tracker != nil {
				levels = "key,user,team,tag"
			}
			slog.Warn(orgNotSeededWarning, "org_id", orgID, "levels", levels, "reason", reason, "window", lateOrgConfigWindow.String())
		}
	}
}

// lateOrgDone ends the hold of a late org whose spend was dealt with, unless
// that of another period has come meanwhile.
func (s *spendSeeder) lateOrgDone(orgID string, spend map[string]*tenant.SpendSummary) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.late[orgID].spend) > len(spend) {
		return false
	}
	delete(s.late, orgID)
	s.budgetPlugin.ReleaseLateOrg(orgID)
	return true
}
