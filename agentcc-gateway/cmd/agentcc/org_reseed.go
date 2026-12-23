package main

import (
	"context"
	"fmt"
	"log/slog"
	"net/http"
	"sync"
	"time"

	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// orgReseedReads bounds the reseed's control-plane reads in flight, so a sync
// that changes many orgs at once does not ask for all of them together.
const orgReseedReads = 4

// orgReseedRefusedRetry is the wait after a read the control plane refused
// (refusedForGood).
const orgReseedRefusedRetry = 5 * time.Minute

// orgReseeder reads an org's recorded spend again after its config changed, so
// a budget set in the middle of a period counts what the org spent before it.
//
// It runs in the background, one run per org. Unlike the start-up seed it
// holds no call: until the spend is read, a budget is checked against what the
// gateway itself has counted, and a failed read leaves those counters as they
// are. Like the start-up seed it keeps trying, on the same schedule and under
// the same read bounds, until every budget period of the org is read, the org
// has no budget left or the gateway shuts down. Only a read the control plane
// refused waits longer (orgReseedRefusedRetry).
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
	logged := map[string]string{}
	for r.seed(orgID, changed, logged) || !r.finish(orgID, changed) {
	}
}

// seed reads and seeds each budget period of the org, and tries the periods
// that failed again until none is left. It reports true when the config
// changed before that: the org then needs a new pass. logged is the last
// failure logged for each period, so a failure is logged when it starts or
// becomes another one, not on each try.
func (r *orgReseeder) seed(orgID string, changed <-chan struct{}, logged map[string]string) bool {
	done := map[string]bool{}
	backoff := seedFirstBackoff
	for {
		failed, refused := false, true
		r.plugin.ReseedOrg(orgID, "", func(period string) *tenant.SpendSummary {
			if done[period] {
				return nil
			}
			summary, err := r.read(orgID, period)
			if err != nil {
				failed = true
				refused = refused && refusedForGood(err)
				_, status := seedErrorClass(err)
				reason := seedFailureReason(err)
				if state := fmt.Sprint(reason, status); logged[period] != state && r.ctx.Err() == nil {
					logged[period] = state
					slog.Warn("org budget reseed failed; retrying; until then its budgets count only the spend the gateway recorded itself",
						"org_id", orgID, "period", period, "reason", reason, "status", status)
				}
				return nil
			}
			done[period] = true
			delete(logged, period)
			return summary
		})
		if !failed {
			return false
		}
		pause := backoff
		if refused {
			pause = orgReseedRefusedRetry
		}
		wait := time.NewTimer(pause)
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

// refusedForGood reports a 4xx answer that the same request will get again:
// the token, the path or the query is wrong. A timeout or a rate limit is not.
func refusedForGood(err error) bool {
	_, status := seedErrorClass(err)
	return status >= 400 && status < 500 && status != http.StatusRequestTimeout && status != http.StatusTooManyRequests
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
