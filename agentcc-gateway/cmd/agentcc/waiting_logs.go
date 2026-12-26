package main

import (
	"cmp"
	"context"
	"errors"
	"log/slog"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// errLogsBeingDelivered is a read of the recorded spend during which waiting
// request logs were delivered, each time it was tried.
var errLogsBeingDelivered = errors.New("spend sync: request logs were being delivered during every read")

// firstRereadWait is the wait before a read is repeated because waiting logs
// were delivered during it. It doubles each time, up to seedMaxBackoff.
const firstRereadWait = 250 * time.Millisecond

// readWaitingTimeout bounds one read of all waiting logs. keepWaitingLogs is how
// long what was read is kept for the next read.
const (
	readWaitingTimeout = 2 * time.Minute
	keepWaitingLogs    = time.Minute
)

// waitingLogs are the request logs that wait in Redis or in the state folder
// until the control plane takes them. Their spend is not in what the control plane has recorded, so
// every read of the recorded spend adds it (addTo).
type waitingLogs struct {
	spool logspool.Spool // nil on a gateway that keeps no logs
	key   []byte
	// sender sends those of the logs that the control plane may have already
	// (LogFlusher). Nil when this gateway sends none.
	sender logSender // sendWith
	// doubts has the seeds with spend that can count twice.
	doubts doubts
	// longestCall is how long a request can run.
	longestCall time.Duration

	// turn is held by the one that reads the waiting logs, and with it last, what
	// was read before. The logs can be many and each org asks for them, so they
	// are read by one at a time, and each batch once.
	turn   chan struct{}
	last   *logspool.Raw
	seen   atomic.Pointer[logspool.Raw] // the newest last, without a turn
	forget *time.Timer
	pauses pauses
	// unreadable is set when the logs could not be read, and that was logged.
	unreadable atomic.Bool
}

// logSender is what the seed needs of the LogFlusher.
type logSender interface {
	SendUnsure(context.Context, logspool.Lease) bool
	Watch(logging.SpendWatcher)
	HoldNew(now func()) (release func() (heldAll bool))
	Flush() bool
	Lost() logging.Lost
}

// sendWith makes sender send the logs in doubt, and tell of those that come in.
func (w *waitingLogs) sendWith(sender logSender) {
	w.sender = sender
	sender.Watch(&w.doubts)
}

// lostLogs are the logs that this gateway has lost, and those that any has dropped
// from the spool, until the waiting logs were read last.
type lostLogs struct {
	mine  logging.Lost
	spool *logspool.Raw
}

func (w *waitingLogs) lost() lostLogs {
	l := lostLogs{spool: w.seen.Load()}
	if w.sender != nil {
		l.mine = w.sender.Lost()
	}
	return l
}

// sameFor reports whether the org has lost none between l and later.
func (l lostLogs) sameFor(org string, later lostLogs) bool {
	return l.mine.Of(org) == later.mine.Of(org) && l.spool.LostOf(org) == later.spool.LostOf(org)
}

func newWaitingLogs(spool logspool.Spool, key []byte, longestCall time.Duration) *waitingLogs {
	return &waitingLogs{spool: spool, key: key, longestCall: longestCall, turn: make(chan struct{}, 1),
		pauses: pauses{turn: pauseTurn, deliveries: deliveryTurn}}
}

// spendQuery is one read of the recorded spend.
type spendQuery struct {
	org    string // "" is all of them
	period string
	// holds reports whether calls can be held until this is read. Its first try
	// then waits until the deliveries pause, as every further try does.
	holds func() bool
	// slots bounds the queries that run at once; nil does not.
	slots chan struct{}
	// read asks the control plane.
	read func(ctx context.Context) (*tenant.SpendSummary, error)
	// floor, if set, is called with an answer while the spend of waiting logs is
	// still to be added to it.
	floor func(*tenant.SpendSummary)
	// again is set for the second read (spendSeeder.recount): it needs all of the
	// waiting logs, and its answer seeds nothing.
	again bool
}

// addTo is the spend that q reads, with that of the logs that wait after it. Logs
// that were delivered meanwhile may be in the answer or not, so the answer is then
// dropped and read again, until none were or ctx ends. Logs that start to wait
// meanwhile do not matter: they are not in the answer. Those that may be in the
// answer although they wait are sent before the read (pause); the spend of those
// that are left is in the summary, and Sure is the summary without it. When the
// waiting logs cannot be read, the answer is used without them.
func (w *waitingLogs) addTo(ctx context.Context, q spendQuery) (*tenant.SpendSummary, error) {
	patient := q.holds()
	for wait := firstRereadWait; ; wait = min(2*wait, seedMaxBackoff) {
		summary, delivered, err := w.tryAddTo(ctx, q, patient)
		if !delivered {
			return summary, err
		}
		patient = true
		slog.Info("spend seed: waiting request logs were delivered during the read; reading again", "period", q.period, "wait", wait.String())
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

// tryAddTo is addTo with one read. It reports whether logs were delivered
// meanwhile. It pauses the deliveries if it can do so at once. With patient it
// waits for that, but not when there is nothing to deliver.
func (w *waitingLogs) tryAddTo(ctx context.Context, q spendQuery, patient bool) (_ *tenant.SpendSummary, delivered bool, _ error) {
	if q.slots != nil {
		select {
		case q.slots <- struct{}{}:
			defer func() { <-q.slots }()
		case <-ctx.Done():
			return nil, false, ctx.Err()
		}
	}
	if w == nil || w.spool == nil {
		summary, err := q.read(ctx)
		return summary, false, err
	}
	wait := patient
	if wait {
		waiting, _ := w.ids(ctx)
		wait = len(waiting) > 0
	}
	p := w.pause(ctx, wait, false)
	defer p.resume()
	before, spoolErr := w.ids(ctx)
	summary, err := q.read(ctx)
	if err != nil || summary == nil {
		return summary, false, err
	}
	if len(before) > 0 && q.floor != nil {
		q.floor(summary)
	}
	now, err := w.now(ctx)
	switch {
	case ctx.Err() != nil:
		return nil, false, ctx.Err()
	case (spoolErr != nil || err != nil) && q.again:
		return nil, false, cmp.Or(spoolErr, err)
	case spoolErr != nil || err != nil:
		if !w.unreadable.Swap(true) {
			slog.Warn("spend seed: the request-log spool could not be read; seeding without it", "error", cmp.Or(spoolErr, err))
		}
		return summary, false, nil
	case now.Delivered(before), now.Unsure() && (p.sure || !patient): // or sent, and not answered
		return nil, true, nil
	case !p.paused && !patient && len(before) > 0:
		// Another gateway delivers. One of an older version does not mark what it
		// sends (logspool.Lease.Sending).
		return nil, true, nil
	}
	start := logspool.SummaryPeriodStart(summary, q.period, time.Now())
	spend, doubt := now.Parts(q.org, q.period, start)
	certain := logspool.Merge(summary, spend, q.period, start)
	if doubt.Empty() {
		return certain, false, nil
	}
	merged := logspool.Merge(certain, doubt, q.period, start)
	merged.Sure = certain
	if !q.again {
		merged.Doubt = w.doubts.begin(q, start, summary, merged, doubt, w.lost())
		w.pauses.countsTwice()
	}
	return merged, false, nil
}

// A read waits pauseWait at the most for the lease that it pauses the deliveries
// with, and asks for it every pausePoll. A gateway that delivers gives the lease up
// after two seconds (logging.drainTurn) and the batch it is sending: that one may be
// in the recorded spend already. One that was killed holds it until it runs out.
const (
	pauseWait = 10 * time.Second
	pausePoll = 100 * time.Millisecond
)

// After pauseTurn the reads let the deliveries have the lease for deliveryTurn: a
// control plane that takes logs may not answer the reads.
const (
	pauseTurn    = 30 * time.Second
	deliveryTurn = 1500 * time.Millisecond
)

// pauses is the pause that the running reads share.
type pauses struct {
	turn, deliveries time.Duration // pauseTurn and deliveryTurn, but in tests

	mu     sync.Mutex
	reads  int
	resume func() // nil when no read has the lease
	from   time.Time
	// sure is set when no log waited at the start of the pause that the control
	// plane may have already, and twice is when spend was last used without that.
	sure  bool
	twice time.Time
	// next is when a read may pause the deliveries again. Until noWait none waits
	// for the lease, as another has just waited in vain.
	next, noWait time.Time
}

// countsTwice notes that the spend of logs is used that the control plane may have
// already, and does not take now. A budget does not wait for that; it is corrected
// later (spendSeeder.recount).
func (p *pauses) countsTwice() {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.twice.IsZero() {
		slog.Warn("spend seed: the control plane does not take request logs that it may have already; their spend can count twice until it does")
	}
	p.twice = time.Now()
}

// unsure reports whether the control plane may have some of the waiting logs, sent
// by this gateway or by another one.
func (w *waitingLogs) unsure(ctx context.Context) bool {
	ids, err := w.spool.Unsure(ctx)
	return err != nil || len(ids) > 0
}

// pause is what a read got of the pause that it asked for.
type pause struct {
	resume func()
	paused bool // no other gateway delivers until resume is called
	sure   bool // no log waits that the control plane may have already
}

// pause keeps every gateway on this spool from delivering waiting logs until
// resume is called: they deliver under a lease, and the read then has it. Without
// that, a delivery of many batches would make each read start again, and the calls
// that wait for one would be refused until all are delivered. A read that does not
// get the lease, at once or, with patient, in pauseWait, goes on without it. The
// pause starts with sending the logs that the control plane may have although they
// wait, as when a gateway was killed before the answer came; not when the control
// plane has just refused them, but for a read with sendNow.
func (w *waitingLogs) pause(ctx context.Context, patient, sendNow bool) pause {
	for end := time.Now().Add(pauseWait); ; {
		resume, sure, err := w.tryPause(ctx, end, sendNow)
		if resume != nil {
			return pause{resume: resume, paused: true, sure: sure}
		}
		if err != nil || ctx.Err() != nil || !patient {
			return pause{resume: func() {}, sure: !w.unsure(ctx)}
		}
		select {
		case <-ctx.Done():
		case <-time.After(pausePoll):
		}
	}
}

// errNoPause is why a read that waited for the lease until end goes on without it.
var errNoPause = errors.New("another gateway keeps the lease")

// tryPause returns nil when others have the lease, or are to have it.
func (w *waitingLogs) tryPause(ctx context.Context, end time.Time, sendNow bool) (resume func(), sure bool, _ error) {
	p := &w.pauses
	p.mu.Lock()
	defer p.mu.Unlock()
	now := time.Now()
	ours := p.resume != nil
	if !ours && !now.Before(p.next) {
		lease, err := w.spool.Acquire(ctx)
		if err != nil {
			return nil, false, err
		}
		if lease != nil {
			p.resume, p.from = logspool.Keep(lease), now
			ours = true
			p.sure = !w.unsure(ctx)
			// Not for each org's own read while the control plane takes none.
			if !p.sure && w.sender != nil && (sendNow || now.Sub(p.twice) >= p.turn) {
				p.sure = w.sender.SendUnsure(ctx, lease)
			}
		}
	}
	if !ours || now.Sub(p.from) >= p.turn {
		if now.After(end) {
			p.noWait = now.Add(p.turn)
		}
		if now.Before(p.noWait) {
			return nil, false, errNoPause
		}
		return nil, false, nil
	}
	p.reads++
	return func() {
		p.mu.Lock()
		defer p.mu.Unlock()
		if p.reads--; p.reads > 0 {
			return
		}
		p.resume()
		p.resume = nil
		if time.Since(p.from) >= p.turn {
			p.next = time.Now().Add(p.deliveries)
		}
	}, p.sure, nil
}

func (w *waitingLogs) ids(ctx context.Context) ([]string, error) {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	return w.spool.Waiting(ctx)
}

// now is the spend of the logs that wait now: when the caller has its turn, never
// what another read before that.
func (w *waitingLogs) now(ctx context.Context) (*logspool.Raw, error) {
	select {
	case w.turn <- struct{}{}:
		defer func() { <-w.turn }()
	case <-ctx.Done():
		return nil, ctx.Err()
	}
	ctx, cancel := context.WithTimeout(ctx, readWaitingTimeout)
	defer cancel()
	raw, err := w.spool.Snapshot(ctx, w.last, w.key)
	if err != nil {
		return nil, err
	}
	w.last = raw
	w.seen.Store(raw)
	w.unreadable.Store(false)
	if w.forget == nil {
		w.forget = time.AfterFunc(keepWaitingLogs, func() {
			w.turn <- struct{}{}
			w.last = nil
			<-w.turn
		})
	}
	w.forget.Reset(keepWaitingLogs)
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
