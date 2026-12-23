package main

import (
	"cmp"
	"context"
	"errors"
	"log/slog"
	"net/http"
	"sync"
	"sync/atomic"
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

// readWaitingTimeout bounds one read of all waiting logs. In a state folder they
// can be hundreds of megabytes after a long outage.
const readWaitingTimeout = 2 * time.Minute

// waitingLogs are the request logs that wait in Redis or in the state folder
// until the control plane takes them. Their spend is not in what the control
// plane has recorded, so every read of the recorded spend adds it (addTo).
type waitingLogs struct {
	spool logspool.Spool // nil on a gateway that keeps no logs
	key   []byte
	// drains is odd while this gateway delivers a batch (LogFlusher.HoldDrain).
	// Until that is answered the batch still waits, and may be in the recorded
	// spend already.
	drains atomic.Uint64
	// sendUnsure sends those of the logs that the control plane may have
	// already, and reports whether none of them is left
	// (LogFlusher.SendUnsure). Nil when this gateway sends none.
	sendUnsure func(context.Context) bool

	mu sync.Mutex
	// unsureSince is when the recorded spend was first read while such logs were
	// left, zero when none were. unsureLogged is set once that was given up.
	unsureSince  time.Time
	unsureLogged bool
	// last is the last full read. An org's own read is made for each org, and
	// the logs can be many: they are read again only when others wait.
	last   *logspool.Raw
	warned bool // the logs could not be read, and that was logged
}

// addTo runs read, which asks the control plane for the spend it has recorded,
// and adds what waits after it. Logs that were delivered meanwhile may be in the
// answer or not, so the answer is then dropped and read again, until none were or
// ctx ends. Logs that start to wait meanwhile do not matter: they are not in the
// answer. Before it reads, the logs that may be in the answer although they wait
// are sent (sendUnsure). When the waiting logs cannot be read, the answer is used
// without them.
func (w *waitingLogs) addTo(ctx context.Context, period string, read func() (*tenant.SpendSummary, error)) (*tenant.SpendSummary, error) {
	if w == nil || w.spool == nil {
		return read()
	}
	for wait := firstRereadWait; ; wait = min(2*wait, seedMaxBackoff) {
		sure := w.sendUnsure == nil || w.sendUnsure(ctx)
		drains := w.drains.Load()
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
		case !w.mayAdd(sure):
		case drains%2 == 0 && drains == w.drains.Load() && !now.Delivered(before):
			start := logspool.SummaryPeriodStart(summary, period, time.Now())
			return logspool.Merge(summary, now.Spend(period, start), period, start), nil
		}
		slog.Info("spend seed: waiting request logs were delivered during the read, or may be in it; reading again", "period", period, "wait", wait.String())
		select {
		case <-ctx.Done():
			return nil, errLogsBeingDelivered
		case <-time.After(wait):
		}
	}
}

// mayAdd reports whether the spend of the waiting logs can be added to what was
// read: when no log is left that may be in both (sure), or when the control plane
// did not take those for holdLogsFor although it answers. A budget must not wait
// for that for good, and counts them twice at the worst.
func (w *waitingLogs) mayAdd(sure bool) bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	switch {
	case sure:
		w.unsureSince, w.unsureLogged = time.Time{}, false
		return true
	case w.unsureSince.IsZero():
		w.unsureSince = time.Now()
	}
	if time.Since(w.unsureSince) < holdLogsFor {
		return false
	}
	if !w.unsureLogged {
		slog.Warn("spend seed: the control plane does not take request logs that it may have already; their spend can count twice until the next restart")
	}
	w.unsureLogged = true
	return true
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
	ctx, cancel := context.WithTimeout(ctx, readWaitingTimeout)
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

// holdLogsFor is how long the waiting logs are still held at the most once the
// control plane answers a read or takes a log.
var holdLogsFor = time.Minute

// letLogsGo lets the logs that waited when the gateway started go to the control
// plane. The seed calls it when it is over: a delivery during a read makes the
// gateway read again, so the start of the deliveries waits for the first reads.
func (s *spendSeeder) letLogsGo() {
	s.logsGo.Do(func() { close(s.logsMayGo) })
}

// letLogsGoSoon is for a seed that is not over although the control plane is
// there, as with one period that it cannot tell or that takes too long. The logs
// do not wait for that for good.
func (s *spendSeeder) letLogsGoSoon() {
	s.logsGoLater.Do(func() { time.AfterFunc(holdLogsFor, s.letLogsGo) })
}

// answered reports whether the control plane gave an answer to the read that
// failed with err, so that it can take request logs too.
func answered(err error) bool {
	var status *tenant.SpendSyncStatusError
	if errors.As(err, &status) {
		return status.StatusCode != http.StatusBadGateway && status.StatusCode != http.StatusServiceUnavailable && status.StatusCode != http.StatusGatewayTimeout
	}
	return errors.Is(err, tenant.ErrSpendSummaryTooLarge) || errors.Is(err, errSpendOfAnotherPeriod)
}
