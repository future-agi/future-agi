package main

import (
	"context"
	"log/slog"
	"sync"
	"time"

	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// orgReseedReads bounds the reseed's control-plane reads in flight, so a sync
// that changes many orgs at once does not ask for all of them together.
const orgReseedReads = 4

// orgReseeder reads an org's recorded spend again after its config changed, so
// a budget set in the middle of a period counts what the org spent before it.
//
// It runs in the background, one run per org. Unlike the start-up seed it
// holds no call: until the spend is read, a budget is checked against what the
// gateway itself has counted, and a failed read leaves those counters as they
// are. Like the start-up seed it keeps trying, on the same schedule and under
// the same read bounds, until every budget period of the org is read or the
// gateway shuts down.
type orgReseeder struct {
	ctx    context.Context
	url    string
	token  string
	plugin *budgetplugin.Plugin
	reads  chan struct{}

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
	for r.seed(orgID, changed) || !r.finish(orgID, changed) {
	}
}

// seed reads and seeds each budget period of the org, and tries the periods
// that failed again until none is left. It reports true when the config
// changed before that: the org then needs a new pass.
func (r *orgReseeder) seed(orgID string, changed <-chan struct{}) bool {
	done := map[string]bool{}
	backoff := seedFirstBackoff
	for attempt := 1; ; attempt++ {
		failed := false
		r.plugin.ReseedOrg(orgID, "", func(period string) *tenant.SpendSummary {
			if done[period] {
				return nil
			}
			summary, err := r.read(orgID, period)
			if err != nil {
				failed = true
				// The first failure, then about every five minutes.
				if attempt%10 == 1 && r.ctx.Err() == nil {
					slog.Warn("org budget reseed failed; retrying; until then its budgets count only the spend the gateway recorded itself",
						"org_id", orgID, "period", period, "attempt", attempt, "reason", seedFailureReason(err))
				}
				return nil
			}
			done[period] = true
			return summary
		})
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
		backoff = nextSeedBackoff(backoff)
	}
}

func (r *orgReseeder) read(orgID, period string) (*tenant.SpendSummary, error) {
	select {
	case r.reads <- struct{}{}:
		defer func() { <-r.reads }()
	case <-r.ctx.Done():
		return nil, r.ctx.Err()
	}
	ctx, cancel := context.WithTimeout(r.ctx, seedAttemptTimeout)
	defer cancel()
	return tenant.SyncOrgSpendFromControlPlane(ctx, r.url, r.token, period, orgID)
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
