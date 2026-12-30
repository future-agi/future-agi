package accountpool

import (
	"net/http"
	"strconv"
	"sync"
	"testing"
)

// An account's quota is read for every pooled request and written by every
// answer and usage check. Go ends the whole process when a map is iterated
// while it is written, which no recover catches.
func TestSnapshotWhileAnswersAreRecorded(t *testing.T) {
	const workers, rounds = 4, 500
	q := NewQuotaTracker()
	acct := &Account{ID: "a1", WorkspaceID: "w", Provider: "anthropic"}

	run := func(wg *sync.WaitGroup, step func(n int)) {
		for range workers {
			wg.Add(1)
			go func() {
				defer wg.Done()
				for n := range rounds {
					step(n)
				}
			}()
		}
	}
	var wg sync.WaitGroup
	run(&wg, func(n int) {
		h := http.Header{}
		h.Set("anthropic-ratelimit-unified-5h-utilization", strconv.FormatFloat(float64(n%100)/100, 'f', 2, 64))
		h.Set("anthropic-ratelimit-unified-7d-utilization", "0.5")
		q.ObserveResponse(acct.ID, "", http.StatusOK, h)
	})
	run(&wg, func(int) {
		q.ApplyUsageProbe(acct.ID, UsageProbeUpdate{Source: "upstream_probe", Windows: []QuotaWindow{
			{Name: "primary", UsedPct: 1}, {Name: "secondary", UsedPct: 2},
		}})
	})
	run(&wg, func(int) { _ = q.Snapshot(acct) })
	wg.Wait()

	if len(q.Snapshot(acct).Windows) == 0 {
		t.Fatal("the snapshot has no windows, so the test read and wrote no shared map")
	}
}
