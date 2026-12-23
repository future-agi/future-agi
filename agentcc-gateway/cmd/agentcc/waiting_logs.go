package main

import (
	"cmp"
	"context"
	"errors"
	"log/slog"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// errLogsBeingDelivered is a read of the recorded spend during which waiting
// request logs were delivered, each time it was tried.
var errLogsBeingDelivered = errors.New("spend sync: request logs were being delivered during every read")

// firstRereadWait is the wait before a read is repeated because waiting logs
// were delivered during it. It doubles each time, up to seedMaxBackoff.
const firstRereadWait = 250 * time.Millisecond

// waitingLogs are the request logs that wait in Redis until the control plane
// takes them. Their spend is not in what the control plane has recorded, so
// every read of the recorded spend adds it (addTo).
type waitingLogs struct {
	spool *logspool.Store // nil on a gateway that keeps no logs in Redis
	key   []byte
	// longestCall is how long a request can run.
	longestCall time.Duration

	mu sync.Mutex
	// last is the last full read. An org's own read is made for each org, and
	// the logs can be many: they are read again only when others wait.
	last   *logspool.Raw
	warned bool // the logs could not be read, and that was logged
}

// addTo runs read, which asks the control plane for the spend it has recorded,
// and adds what waits after it. Logs that were delivered meanwhile may be in the
// answer or not, so the answer is then dropped and read again, until none were or
// ctx ends. Logs that start to wait meanwhile do not matter: they are not in the
// answer. When the waiting logs cannot be read, the answer is used without them.
func (w *waitingLogs) addTo(ctx context.Context, period string, read func() (*tenant.SpendSummary, error)) (*tenant.SpendSummary, error) {
	if w == nil || w.spool == nil {
		return read()
	}
	for wait := firstRereadWait; ; wait = min(2*wait, seedMaxBackoff) {
		before, spoolErr := w.ids(ctx)
		summary, err := read()
		if err != nil || summary == nil {
			return summary, err
		}
		now, err := w.now(ctx)
		switch {
		case ctx.Err() != nil:
			return nil, ctx.Err()
		case spoolErr != nil || err != nil:
			w.unread(cmp.Or(spoolErr, err))
			return summary, nil
		case !now.Delivered(before):
			start := logspool.SummaryPeriodStart(summary, period, time.Now())
			return logspool.Merge(summary, now.Spend(period, start), period, start), nil
		}
		slog.Info("spend seed: waiting request logs were delivered during the read; reading again", "period", period, "wait", wait.String())
		select {
		case <-ctx.Done():
			return nil, errLogsBeingDelivered
		case <-time.After(wait):
		}
	}
}

// recordedAfter is how long after a request ended its log is surely with the
// control plane, unless it waits in Redis. It is sent within seconds.
const recordedAfter = time.Hour

// recorded is the time before which every request's log is with the control plane
// (tenant.SpendReader.Read). None is known to be when the logs that wait cannot be
// read.
func (w *waitingLogs) recorded(ctx context.Context) time.Time {
	until := time.Now().Add(-recordedAfter)
	if w == nil {
		return until
	}
	until = until.Add(-w.longestCall)
	if w.spool == nil {
		return until
	}
	raw, err := w.now(ctx)
	if err != nil {
		return time.Time{}
	}
	return raw.Oldest(until)
}

func (w *waitingLogs) ids(ctx context.Context) ([]string, error) {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	return w.spool.Waiting(ctx)
}

// now is the spend of the logs that wait now.
func (w *waitingLogs) now(ctx context.Context) (*logspool.Raw, error) {
	ids, err := w.ids(ctx)
	if err != nil {
		return nil, err
	}
	w.mu.Lock()
	last := w.last
	w.mu.Unlock()
	if last != nil && last.SameAs(ids, logspool.PeriodStart(w.spool.Period(), time.Now())) {
		return last, nil
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	raw, err := w.spool.Snapshot(ctx, w.key)
	if err != nil {
		return nil, err
	}
	w.mu.Lock()
	w.last, w.warned = raw, false
	w.mu.Unlock()
	return raw, nil
}

// alone is the spend of the waiting logs, for a period that the control plane
// does not answer for. Nil when none waits.
func (w *waitingLogs) alone(ctx context.Context, period string) *tenant.SpendSummary {
	if w.spool == nil {
		return nil
	}
	raw, err := w.now(ctx)
	if err != nil {
		return nil
	}
	start := logspool.PeriodStart(period, time.Now())
	spend := raw.Spend(period, start)
	if spend.Empty() {
		return nil
	}
	return logspool.Merge(nil, spend, period, start)
}

// unread logs that a summary is used without the waiting logs, as they cannot be
// read: once until they can.
func (w *waitingLogs) unread(err error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if !w.warned {
		slog.Warn("spend seed: the request-log spool could not be read; seeding without it", "error", err)
	}
	w.warned = true
}
