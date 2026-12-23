package main

import (
	"errors"
	"log/slog"
	"maps"
	"slices"
	"strings"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// errSpendOfAnotherWindow is a spend summary for another day, week or month
// than the gateway's current one, as when the period ended during the read.
var errSpendOfAnotherWindow = errors.New("spend sync: the summary is not for the current period")

// otherPeriodSeed seeds the budget levels, the node's own and the orgs', that
// count over another period than the gateway's default one. It reads each such
// period from the control plane until that succeeds, and holds the blocking
// levels of the period meanwhile, as the default period's were held.
type otherPeriodSeed struct {
	*spendSeeder
	spooled *logspool.Raw
	log     *seedRetryLog
	// read holds the periods that are seeded, each with its summary. The
	// default period has none: seedSummary seeded it.
	read map[string]*tenant.SpendSummary
	// left is what the hold was last told to be unread.
	left []string
	// orgs is how many org configs the summaries in read were seeded for.
	orgs int
	// configsBy ends the wait for the org configs, which name the periods of
	// the orgs' budgets.
	configsBy time.Time
	attempt   int
	backoff   time.Duration
	wait      time.Duration // before the next pass
}

// defaultPeriodSeeded lifts the hold on the default period's budgets, then
// seeds the other periods: one try of each here, and the retries in the
// background.
func (s *spendSeeder) defaultPeriodSeeded(period string, spooled *logspool.Raw, orgs, attempts int, retryLog *seedRetryLog) {
	if s.budgetPlugin == nil {
		logSpendSeeded(orgs, attempts)
		return
	}
	o := &otherPeriodSeed{spendSeeder: s, spooled: spooled, log: retryLog, backoff: seedFirstBackoff,
		read:      map[string]*tenant.SpendSummary{budgetpkg.CanonicalPeriod(period): nil},
		configsBy: time.Now().Add(lateOrgConfigWindow)}
	o.left = o.unread()
	o.tellHold()
	logSpendSeeded(orgs, attempts)
	if o.pass() {
		return
	}
	s.goBackground(func() {
		for {
			s.sleep(o.wait)
			if s.stopped() || o.pass() {
				return
			}
		}
	})
}

// pass tries each period that is not read yet once, and reports whether the
// seed is over. A period that fails does not keep the others held.
func (o *otherPeriodSeed) pass() bool {
	if n := o.tenantStore.Count(); n != o.orgs {
		// A period is read once, so it is seeded again for a config that
		// arrived since. A seed is a floor, never an addition.
		o.orgs = n
		for _, summary := range o.read {
			o.seedOrgs(summary)
		}
	}
	if left := o.unread(); !slices.Equal(left, o.left) {
		o.left = left
		o.tellHold()
	}
	if len(o.left) == 0 {
		// With budgets of the node's own, seedSummary has not waited for the
		// org configs, so they may still be on their way.
		if o.tracker != nil && o.orgs == 0 && time.Now().Before(o.configsBy) {
			o.wait = lateOrgConfigPoll
			return false
		}
		o.budgetPlugin.MarkSpendSeeded()
		return true
	}

	o.attempt++
	o.log.otherPeriods(o.left)
	o.log.attemptStarted(o.attempt)
	var failed error
	trying := o.left
	for _, period := range trying {
		summary, err := o.fetch(period)
		if o.ctx.Err() != nil {
			return false
		}
		if err == nil && (summary == nil || summary.Period != period || !summary.CurrentAt(time.Now())) {
			err = errSpendOfAnotherWindow
		}
		if err != nil {
			failed = err
			continue
		}
		o.seed(period, summary)
		o.left = o.unread()
		o.tellHold()
	}
	if failed == nil {
		slog.Info("spend seed succeeded for the other budget periods", "periods", strings.Join(trying, ", "), "attempts", o.attempt)
		return o.pass()
	}
	o.log.otherPeriods(o.left)
	o.failed(o.log, o.attempt, o.backoff, failed)
	o.wait, o.backoff = o.backoff, nextSeedBackoff(o.backoff)
	return false
}

// unread lists the periods of the node's and the orgs' budgets that are still
// to be read.
func (o *otherPeriodSeed) unread() []string {
	left := map[string]bool{}
	add := func(periods []string) {
		for _, period := range periods {
			if _, read := o.read[period]; !read {
				left[period] = true
			}
		}
	}
	if o.tracker != nil {
		add(o.tracker.OtherSeedPeriods())
	}
	for orgID := range o.tenantStore.GetAll() {
		add(o.budgetPlugin.OrgBudgetPeriods(orgID))
	}
	return slices.Sorted(maps.Keys(left))
}

// tellHold lifts the hold on the periods that are read.
func (o *otherPeriodSeed) tellHold() {
	o.budgetPlugin.SpendSeedRead(slices.Collect(maps.Keys(o.read)), o.left)
}

func (o *otherPeriodSeed) seed(period string, summary *tenant.SpendSummary) {
	start := logspool.SummaryPeriodStart(summary, period, time.Now())
	summary = logspool.Merge(summary, spooledRaw(o.spooled).Spend(period, start), period, start)
	if o.tracker != nil {
		seedNodeTracker(o.tracker, period, summary)
	}
	o.read[period] = summary
	o.seedOrgs(summary)
}

func (o *otherPeriodSeed) seedOrgs(summary *tenant.SpendSummary) {
	if summary == nil {
		return
	}
	for orgID := range summary.Orgs {
		o.budgetPlugin.SeedOrgFromSummary(orgID, summary)
	}
}
