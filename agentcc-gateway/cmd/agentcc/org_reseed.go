package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"sync"
	"time"

	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// orgReseedReads bounds the reseed's control-plane reads in flight, so a sync
// that changes many orgs at once does not ask for all of them together.
const orgReseedReads = 4

// orgReseedMaxBackoff is the longest wait between two tries. It is longer than
// the start-up seed's, which holds calls until it succeeds: orgs whose read
// always fails or times out must leave the slots to the others.
const orgReseedMaxBackoff = 5 * time.Minute

// orgReseeder reads an org's recorded spend again after its config changed, so
// a budget set in the middle of a period counts what the org spent before it.
//
// It runs in the background, one run per org. Unlike the start-up seed it
// holds no call: until the spend is read, a budget is checked against what the
// gateway itself has counted, and a failed read leaves those counters as they
// are. So the first answer of the control plane counts at once, and the waiting
// request logs as soon as their spend can be added. While the start-up seed
// still holds the org, a read that succeeds ends that hold (Plugin.ReseedOrg).
// It tries again, with growing waits, until every budget period of the org is
// read, the org has no budget left or the gateway shuts down. Only a control
// plane that cannot be asked for one org is not asked again
// (tenant.ErrOrgSpendUnsupported).
type orgReseeder struct {
	ctx    context.Context
	url    string
	token  string
	plugin *budgetplugin.Plugin
	// waiting are the request logs whose spend the control plane does not have
	// yet; nil adds none.
	waiting *waitingLogs
	// seededInDoubt is spendSeeder.seededInDoubt. Nil when waiting is.
	seededInDoubt func(summary *tenant.SpendSummary, orgID string)
	reads         chan struct{}

	mu sync.Mutex
	// running holds the orgs with a run, each with the mark that its config
	// changed again since the run last looked.
	running map[string]chan struct{}
}

func newOrgReseeder(ctx context.Context, url, token string, plugin *budgetplugin.Plugin) *orgReseeder {
	return &orgReseeder{ctx: ctx, url: url, token: token, plugin: plugin,
		reads: make(chan struct{}, orgReseedReads), running: make(map[string]chan struct{})}
}

// orgChanged starts the org's reseed and returns at once. During a run it marks
// the org instead: the read in flight is kept, as a slow one would otherwise
// never finish for an org whose config changes often, and the run then reads
// again for the new config.
func (r *orgReseeder) orgChanged(orgID string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if changed, ok := r.running[orgID]; ok {
		select {
		case changed <- struct{}{}:
		default: // already marked
		}
		return
	}
	changed := make(chan struct{}, 1)
	r.running[orgID] = changed
	go r.run(orgID, changed)
}

func (r *orgReseeder) run(orgID string, changed chan struct{}) {
	logged := map[string]string{}
	readers := map[string]*tenant.SpendReader{}
	for r.seed(orgID, changed, logged, readers) || !r.finish(orgID, changed) {
	}
}

// seed reads and seeds each budget period of the org, and tries the periods
// that failed again until none is left. It reports true when the config
// changed before that: the org then needs a new pass. logged is the last
// failure logged for each period, so a failure is logged when it starts or
// becomes another one, not on each try. readers has a reader for each period that
// is not read yet.
func (r *orgReseeder) seed(orgID string, changed <-chan struct{}, logged map[string]string, readers map[string]*tenant.SpendReader) bool {
	done := map[string]bool{}
	backoff := seedFirstBackoff
	for {
		failed := false
		var inDoubt []*tenant.SpendSummary
		r.plugin.ReseedOrg(orgID, "", func(period string) *tenant.SpendSummary {
			if done[period] {
				return nil
			}
			if readers[period] == nil {
				readers[period] = tenant.NewSpendReader(r.url, r.token, period, orgID, r.reads)
			}
			summary, err := r.read(readers[period], orgID, period)
			if err != nil {
				retry := !errors.Is(err, tenant.ErrOrgSpendUnsupported)
				failed = failed || retry
				done[period] = !retry
				_, status := seedErrorClass(err)
				reason := seedFailureReason(err)
				if state := fmt.Sprint(reason, status); logged[period] != state && r.ctx.Err() == nil {
					logged[period] = state
					slog.Warn("org budget reseed failed; until one succeeds its budgets count only the spend the gateway recorded itself",
						"org_id", orgID, "period", period, "reason", reason, "status", status, "retrying", retry)
				}
				return nil
			}
			done[period] = true
			delete(logged, period)
			delete(readers, period)
			if summary != nil && summary.Sure != nil {
				inDoubt = append(inDoubt, summary)
			}
			return summary
		})
		for _, summary := range inDoubt {
			r.seededInDoubt(summary, orgID)
		}
		if !failed {
			return false
		}
		wait := time.NewTimer(backoff)
		select {
		case <-wait.C:
		case <-changed:
			wait.Stop()
			return true
		case <-r.ctx.Done():
			wait.Stop()
			return false
		}
		backoff = min(backoff*3/2, orgReseedMaxBackoff)
	}
}

// read is the org's spend in the current period, that of the waiting request logs
// included: it ends the start-up seed's hold of the org's budgets of that period,
// so it must be all of it.
func (r *orgReseeder) read(reader *tenant.SpendReader, orgID, period string) (*tenant.SpendSummary, error) {
	ctx, cancel := context.WithTimeout(r.ctx, seedAttemptTimeout)
	defer cancel()
	summary, err := r.waiting.addTo(ctx, spendQuery{org: orgID, period: period, holds: r.plugin.SpendSeeding, slots: r.reads,
		read: func(ctx context.Context) (*tenant.SpendSummary, error) { return reader.Read(ctx, r.waiting.recorded) },
		// It counts at once, whenever the waiting logs are delivered.
		floor: func(summary *tenant.SpendSummary) { r.plugin.SeedOrgFromSummary(orgID, summary) }})
	if err == nil && summary != nil && (summary.Period != period || !summary.CurrentAt(time.Now())) {
		return nil, errSpendOfAnotherPeriod
	}
	return summary, err
}

// finish ends the org's run, unless its config changed since the run last
// looked and the gateway is not shutting down.
func (r *orgReseeder) finish(orgID string, changed <-chan struct{}) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	select {
	case <-changed:
		if r.ctx.Err() == nil {
			return false
		}
	default:
	}
	delete(r.running, orgID)
	return true
}
