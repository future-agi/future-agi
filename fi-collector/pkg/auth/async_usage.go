package auth

import (
	"context"
	"errors"
	"log/slog"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

const (
	usageBatchSize     = 128
	usageSubmitTimeout = 5 * time.Second
	// usageWriteTimeout bounds one Redis write of usage events (a worker
	// batch, or a synchronous write).
	usageWriteTimeout = 2 * time.Second
	// maxKeptUsage bounds the events that Redis did not take and that wait to be
	// sent again (keptUsage), as the app's own queue does.
	maxKeptUsage = 10_000
	// The next try comes after firstKeptWait, then after twice as long each
	// time, up to longestKeptWait.
	firstKeptWait   = time.Second
	longestKeptWait = 5 * time.Second
	// While Redis is away new events bring the next try forward: to arrivalWait after
	// the last one, and to fullWait when no more can wait. A try that took slowTry or
	// longer (Redis stays silent) held the queue up, so after it the pause is twice
	// as long as it took.
	arrivalWait = time.Second
	fullWait    = 50 * time.Millisecond
	slowTry     = 500 * time.Millisecond
	// maxUsageRefusals is how often Redis can refuse an event while it takes
	// others, before the event is given up: it is the event then, not Redis.
	maxUsageRefusals = 3
	// usageLossInterval is how often the loss reporter compares the dropped
	// and failed totals with its previous reading.
	usageLossInterval = 60 * time.Second
	// observeIngestCounterTTL keeps monthly byte counters past the month boundary.
	observeIngestCounterTTL = 35 * 24 * time.Hour
)

// ProcessStart is when the collector process started. The admin /metrics
// endpoint and the usage loss line both report it, so a log line and a metric
// sample from the same process carry the same value.
var ProcessStart = time.Now()

type usageFields func() map[string]any

type ingestBytesDelta struct {
	key   string
	bytes int64
}

// usageEntry is one queued event. A non-nil counter adds its bytes to the
// org's monthly ingest byte counter when the entry is attempted. fields may be
// nil (a counter only).
type usageEntry struct {
	fields  usageFields
	counter *ingestBytesDelta
}

// evaluate returns the entry's event fields, or nil when it has none.
func (e usageEntry) evaluate() map[string]any {
	if e.fields == nil {
		return nil
	}
	return e.fields()
}

// counterBytes returns the entry's ingest byte counter delta, if any.
func (e usageEntry) counterBytes() (string, int64, bool) {
	if e.counter == nil || e.counter.bytes <= 0 {
		return "", 0, false
	}
	return e.counter.key, e.counter.bytes, true
}

// addIngestCounter adds c's bytes, if any, to totals.
func addIngestCounter(totals map[string]int64, c *ingestBytesDelta) {
	if c == nil || c.bytes <= 0 {
		return
	}
	totals[c.key] += c.bytes
}

// Each queued closure holds only immutable billing inputs, never the OTLP payload
// or request context. One worker writes queued events in submission order
// without blocking ingest; those that Redis does not take wait and are sent again
// (keptUsage).
type usageWorker struct {
	queue       chan usageEntry
	done        chan struct{}
	closing     chan struct{}
	closingOnce sync.Once
	cancel      context.CancelFunc
	mu          sync.RWMutex
	deadline    time.Time
	dropped     atomic.Uint64
	written     atomic.Uint64
	failed      atomic.Uint64
	kept        atomic.Int64
	closeLog    sync.Once
	stopLoss    context.CancelFunc
	lossDone    chan struct{}
	loss        *usageLossReporter
}

// UsageSnapshot reports the current queue depth (excluding the in-flight batch)
// and process-lifetime outcomes for the buffered billing worker.
type UsageSnapshot struct {
	Queued int `json:"queued"`
	// Kept: events that Redis did not take, waiting to be sent again.
	Kept    int    `json:"kept"`
	Written uint64 `json:"written"`
	// Failed: events lost after a write that failed. One that is kept is not.
	Failed  uint64 `json:"failed"`
	Dropped uint64 `json:"dropped"`
}

func (u *UsageEmitter) UsageSnapshot() UsageSnapshot {
	if u == nil || u.worker == nil {
		return UsageSnapshot{}
	}
	w := u.worker
	return UsageSnapshot{
		Queued:  len(w.queue),
		Kept:    int(w.kept.Load()),
		Written: w.written.Load(),
		Failed:  w.failed.Load(),
		Dropped: w.dropped.Load(),
	}
}

// NewBufferedUsageEmitter starts the collector's best-effort billing worker
// and its loss reporter. Close it before releasing the Postgres and Redis
// clients.
func NewBufferedUsageEmitter(rdb *redis.Client, pg *pgxpool.Pool, log *slog.Logger, maxLen int64) *UsageEmitter {
	return newBufferedUsageEmitter(rdb, pg, log, maxLen, usageLossInterval)
}

// newBufferedUsageEmitter is NewBufferedUsageEmitter with the loss reporter's
// interval; tests shorten it.
func newBufferedUsageEmitter(rdb *redis.Client, pg *pgxpool.Pool, log *slog.Logger, maxLen int64, lossInterval time.Duration) *UsageEmitter {
	u := NewUsageEmitter(rdb, pg, log, maxLen)
	if u == nil {
		return nil
	}
	ctx, cancel := context.WithCancel(context.Background())
	lossCtx, stopLoss := context.WithCancel(context.Background())
	w := &usageWorker{
		queue:    make(chan usageEntry, usageQueueSize),
		done:     make(chan struct{}),
		closing:  make(chan struct{}),
		cancel:   cancel,
		stopLoss: stopLoss,
		lossDone: make(chan struct{}),
	}
	// A new worker's totals are zero, so a loss before the reporter's first
	// reading is still reported.
	w.loss = newUsageLossReporter(UsageSnapshot{}, u.UsageSnapshot, u.log, lossInterval, ProcessStart)
	u.worker = w
	go func() {
		defer close(w.lossDone)
		w.loss.run(lossCtx)
	}()
	go func() {
		defer close(w.done)
		kept := newKeptUsage()
		defer kept.next.Stop()
		for open := true; open; {
			select {
			case first, ok := <-w.queue:
				switch {
				case !ok:
					open = false
				case ctx.Err() != nil:
					u.dropUsage()
				case kept.away && !u.tryNow(ctx, kept):
					u.keepUnsent(kept, first)
				default:
					start := time.Now()
					var failed []queuedUsage
					failed, kept.away = u.writeBatch(ctx, first)
					kept.triedSince(start)
					u.keep(kept, failed)
				}
			case <-kept.next.C:
				u.sendKept(ctx, kept)
			}
		}
		if len(kept.events) == 0 {
			return
		}
		lctx, lcancel := context.WithTimeout(context.Background(), usageWriteTimeout)
		defer lcancel()
		// One more try for what waited, then it is lost.
		u.sendKept(lctx, kept)
		u.loseUsage(kept.events)
		w.kept.Store(0)
	}()
	return u
}

// keptUsage is what Redis did not take. Its events are evaluated, so each keeps
// its event_id on every try: the consumer counts it once, also when Redis had
// taken it and only the answer was lost. Only the worker's goroutine uses it. It
// is in memory: what waits when the process is killed is lost.
type keptUsage struct {
	events []queuedUsage
	// away: Redis took nothing of the last batch. New events then join the
	// waiting ones, because a write of their own would take its time, fail, and
	// let the queue run full meanwhile.
	away bool
	wait time.Duration
	next *time.Timer
	// When the last try ended, and how long it took.
	tried time.Time
	took  time.Duration
}

func newKeptUsage() *keptUsage {
	k := &keptUsage{next: time.NewTimer(longestKeptWait)}
	k.next.Stop()
	return k
}

func (k *keptUsage) triedSince(start time.Time) {
	k.tried = time.Now()
	k.took = k.tried.Sub(start)
}

func (k *keptUsage) full() bool { return len(k.events) >= maxKeptUsage }

// due is how long it still is until a new event may bring the next try forward.
func (k *keptUsage) due() time.Duration {
	pause := arrivalWait
	switch {
	case k.took >= slowTry:
		pause = 2 * k.took
	case k.full():
		pause = fullWait
	}
	return pause - time.Since(k.tried)
}

// tryNow sends what waits, if a try is due, and reports whether Redis takes events
// again. When no more can wait it holds the event that has come, because Redis may be
// back any moment, and those after it stay in the queue as long as that is not half
// full: a caller must never find it full for this.
func (u *UsageEmitter) tryNow(ctx context.Context, kept *keptUsage) bool {
	for {
		if wait := kept.due(); wait > 0 {
			if !kept.full() || wait > fullWait || len(u.worker.queue) > cap(u.worker.queue)/2 {
				return false
			}
			select {
			case <-u.worker.closing:
				return false
			case <-time.After(wait):
			}
		}
		u.sendKept(ctx, kept)
		if !kept.away {
			return true
		}
		if !kept.full() {
			return false
		}
	}
}

// keep lets events that a write did not get to Redis wait for the next try.
func (u *UsageEmitter) keep(kept *keptUsage, events []queuedUsage) {
	if len(events) == 0 {
		return
	}
	if len(kept.events) == 0 {
		u.log.Warn("usage events kept: Redis did not take them", "events", len(events))
		kept.wait = firstKeptWait
		kept.next.Reset(kept.wait)
	}
	room := min(len(events), max(0, maxKeptUsage-len(kept.events)))
	kept.events = append(kept.events, events[:room]...)
	u.loseUsage(events[room:])
	u.worker.kept.Store(int64(len(kept.events)))
}

// keepUnsent keeps an event that no write was tried for. Its byte counter was not
// touched either, so it goes with the event. When too many wait it is let go.
func (u *UsageEmitter) keepUnsent(kept *keptUsage, entry usageEntry) {
	fields := entry.evaluate()
	if fields == nil {
		return
	}
	if kept.full() {
		u.dropUsage()
		return
	}
	u.keep(kept, []queuedUsage{{fields: fields, counter: entry.counter}})
}

// sendKept writes the waiting events, a batch at a time, until Redis takes nothing
// of a batch. What it did not take of the others goes behind them, so that one event
// that it refuses does not hold them up; that one is given up after a few tries.
func (u *UsageEmitter) sendKept(parent context.Context, kept *keptUsage) {
	defer kept.triedSince(time.Now())
	sent := 0
	var again []queuedUsage
	waiting := kept.events
	kept.away = false
	for len(waiting) > 0 && !kept.away {
		n := min(usageBatchSize, len(waiting))
		ctx, cancel := context.WithTimeout(parent, usageWriteTimeout)
		counterTotals := make(map[string]int64)
		failed := u.writeEvents(ctx, waiting[:n], counterTotals)
		u.worker.kept.Store(int64(len(waiting) - n + len(again) + len(failed)))
		if len(counterTotals) > 0 {
			u.flushIngestCounters(ctx, counterTotals)
		}
		cancel()
		sent += n - len(failed)
		kept.away = len(failed) == n
		waiting = waiting[n:]
		for _, q := range failed {
			if q.refused >= maxUsageRefusals {
				u.loseUsage([]queuedUsage{q})
				continue
			}
			again = append(again, q)
		}
	}
	kept.events = append(waiting, again...)
	u.worker.kept.Store(int64(len(kept.events)))
	if sent > 0 {
		u.log.Info("kept usage events sent", "events", sent, "waiting", len(kept.events))
	}
	if len(kept.events) > 0 {
		kept.wait = min(2*kept.wait, longestKeptWait)
		kept.next.Reset(kept.wait)
	}
}

// loseUsage counts events that are given up after their write failed.
func (u *UsageEmitter) loseUsage(events []queuedUsage) {
	u.worker.failed.Add(uint64(len(events)))
}

// writeBatch writes the available backlog: an isolated event never waits to form a
// batch. It returns the events that Redis did not take, and whether it took none.
// The byte counters of events are not theirs any more: they were tried here,
// and a second try could count bytes twice.
func (u *UsageEmitter) writeBatch(parent context.Context, first usageEntry) (failed []queuedUsage, away bool) {
	ctx, cancel := context.WithTimeout(parent, usageWriteTimeout)
	defer cancel()
	var batch []queuedUsage
	counterTotals := make(map[string]int64)
	next := first
collect:
	for i := 1; ; i++ {
		if fields := next.evaluate(); fields != nil {
			batch = append(batch, queuedUsage{fields: fields})
		}
		if key, bytes, ok := next.counterBytes(); ok {
			counterTotals[key] += bytes
		}
		if i == usageBatchSize {
			break
		}
		select {
		case entry, ok := <-u.worker.queue:
			if !ok {
				break collect
			}
			next = entry
		default:
			break collect
		}
	}
	failed = u.writeEvents(ctx, batch, nil)
	if len(counterTotals) > 0 {
		u.flushIngestCounters(ctx, counterTotals)
	}
	return failed, len(failed) > 0 && len(failed) == len(batch)
}

// writeEvents writes a batch and returns the events that Redis did not take. An
// event with a byte counter adds it to counterTotals when it was written.
func (u *UsageEmitter) writeEvents(ctx context.Context, batch []queuedUsage, counterTotals map[string]int64) (failed []queuedUsage) {
	failed, err := u.writePipeline(ctx, batch, counterTotals)
	return u.written(batch, failed, err)
}

// writePipeline writes a batch of usage events to the Redis stream in one pipeline.
func (u *UsageEmitter) writePipeline(ctx context.Context, batch []queuedUsage, counterTotals map[string]int64) (failed []queuedUsage, err error) {
	if len(batch) == 0 {
		return nil, nil
	}
	pipe := u.rdb.Pipeline()
	for _, q := range batch {
		pipe.XAdd(ctx, u.xaddArgs(q.fields))
	}
	cmds, err := pipe.Exec(ctx)
	// A command-level Redis error doesn't invalidate successful sibling replies,
	// and a pipeline-level failure without replies is not a confirmed write.
	notWritten := func(cmd redis.Cmder) bool { return cmd.Err() != nil }
	none := err != nil && !slices.ContainsFunc(cmds, notWritten)
	for i, q := range batch {
		if none || notWritten(cmds[i]) {
			failed = append(failed, q.afterError(cmds[i].Err()))
			continue
		}
		addIngestCounter(counterTotals, q.counter)
	}
	return failed, err
}

// written counts the outcome of a batch and returns what was not written. An event
// that Redis answered with an error while it took others is refused once more.
func (u *UsageEmitter) written(batch, failed []queuedUsage, err error) []queuedUsage {
	if err != nil {
		u.log.Warn("usage batch emit failed", "err", err, "failed", len(failed))
	}
	u.worker.written.Add(uint64(len(batch) - len(failed)))
	for i := range failed {
		if failed[i].answered && len(failed) < len(batch) {
			failed[i].refused++
		}
	}
	return failed
}

func (u *UsageEmitter) flushIngestCounters(ctx context.Context, totals map[string]int64) {
	type counterItem struct {
		key   string
		bytes int64
	}
	items := make([]counterItem, 0, len(totals))
	for key, bytes := range totals {
		if bytes <= 0 {
			continue
		}
		items = append(items, counterItem{key: key, bytes: bytes})
	}
	if len(items) == 0 {
		return
	}
	cpipe := u.rdb.Pipeline()
	for _, item := range items {
		cpipe.IncrBy(ctx, item.key, item.bytes)
		cpipe.ExpireNX(ctx, item.key, observeIngestCounterTTL)
	}
	cmds, err := cpipe.Exec(ctx)
	if err != nil {
		// Fallback for older Redis/miniredis without EXPIRE NX support or a
		// failed pipeline: re-run INCRBY for any key whose INCRBY did not
		// succeed, and apply standard EXPIRE so counters never lose increments
		// or expiration.
		fallback := u.rdb.Pipeline()
		for i, item := range items {
			incrIdx := i * 2
			incrSucceeded := incrIdx < len(cmds) && cmds[incrIdx].Err() == nil
			if !incrSucceeded {
				fallback.IncrBy(ctx, item.key, item.bytes)
			}
			fallback.Expire(ctx, item.key, observeIngestCounterTTL)
		}
		_, _ = fallback.Exec(ctx)
	}
}

// flushEntryCounter adds one entry's ingest byte counter delta under a fresh
// usage write deadline for entries written outside a worker batch.
func (u *UsageEmitter) flushEntryCounter(entry usageEntry) {
	key, bytes, ok := entry.counterBytes()
	if !ok {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), usageWriteTimeout)
	defer cancel()
	u.flushIngestCounters(ctx, map[string]int64{key: bytes})
}

// queuedUsage is an evaluated usageEntry in a worker batch. counter is set for
// an entry that was kept before any write was tried (keepUnsent); otherwise the
// caller adds the entry's counter itself.
type queuedUsage struct {
	fields  map[string]any
	counter *ingestBytesDelta
	// answered: Redis itself answered the last write with an error. refused: how
	// often it did that while it took other events of the same batch.
	answered bool
	refused  int
}

func (q queuedUsage) afterError(err error) queuedUsage {
	var answer redis.Error
	q.answered = errors.As(err, &answer)
	return q
}

func (u *UsageEmitter) submit(emit usageFields) {
	u.submitEntry(usageEntry{fields: emit})
}

func (u *UsageEmitter) submitWithCounter(emit usageFields, counter *ingestBytesDelta) {
	u.submitEntry(usageEntry{fields: emit, counter: counter})
}

// submitEntry submits an entry that may carry an ingest byte counter.
func (u *UsageEmitter) submitEntry(entry usageEntry) {
	w := u.worker
	if w == nil {
		defer u.flushEntryCounter(entry)
		if fields := entry.evaluate(); fields != nil {
			ctx, cancel := context.WithTimeout(context.Background(), usageWriteTimeout)
			defer cancel()
			if err := u.rdb.XAdd(ctx, u.xaddArgs(fields)).Err(); err != nil {
				u.log.Warn("usage event emit failed", "err", err)
			}
		}
		return
	}
	w.mu.RLock()
	if w.deadline.IsZero() {
		select {
		case w.queue <- entry:
			w.mu.RUnlock()
			return
		default:
		}
	}
	w.mu.RUnlock()
	u.dropUsage()
}

// submitContext waits for a bounded worker queue slot until ctx expires or Close
// begins; otherwise the event is dropped and counted.
func (u *UsageEmitter) submitContext(ctx context.Context, emit usageFields) {
	u.submitContextWithCounter(ctx, emit, nil)
}

func (u *UsageEmitter) submitContextWithCounter(ctx context.Context, emit usageFields, counter *ingestBytesDelta) {
	if u == nil {
		return
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if ctx.Err() != nil {
		u.dropUsage()
		return
	}
	if _, ok := ctx.Deadline(); !ok {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, usageSubmitTimeout)
		defer cancel()
	}
	w := u.worker
	entry := usageEntry{fields: emit, counter: counter}
	if w == nil {
		if fields := entry.evaluate(); fields != nil {
			if err := u.rdb.XAdd(ctx, u.xaddArgs(fields)).Err(); err != nil {
				u.log.Warn("usage event emit failed", "err", err)
			}
		}
		if key, bytes, ok := entry.counterBytes(); ok {
			u.flushIngestCounters(ctx, map[string]int64{key: bytes})
		}
		return
	}

	w.mu.RLock()
	if !w.deadline.IsZero() {
		w.mu.RUnlock()
		u.dropUsage()
		return
	}
	select {
	case w.queue <- entry:
		w.mu.RUnlock()
		return
	default:
	}
	select {
	case w.queue <- entry:
		w.mu.RUnlock()
		return
	case <-ctx.Done():
	case <-w.closing:
	}
	w.mu.RUnlock()
	u.dropUsage()
}

// reportUsageLoss logs one "usage loss" warning per interval in which the
// dropped or failed totals grew past last, and nothing while they are
// unchanged, until ctx ends. It only reads the snapshot, so it never holds up
// ingestion. The line carries totals and deltas only, for log-based alerting,
// plus the process start time: totals reset when the process restarts, so a
// reader compares start_time_seconds before subtracting totals across lines.
func reportUsageLoss(ctx context.Context, last UsageSnapshot, snapshot func() UsageSnapshot, log *slog.Logger, interval time.Duration, start time.Time) {
	newUsageLossReporter(last, snapshot, log, interval, start).run(ctx)
}

// usageLossReporter holds the loss reporter's previous reading. Readings are
// serialised, so the periodic reporter, the final reading at Close and a
// failure reported after the reporter stopped never log the same loss twice.
type usageLossReporter struct {
	mu       sync.Mutex
	last     UsageSnapshot
	snapshot func() UsageSnapshot
	log      *slog.Logger
	interval time.Duration
	start    time.Time
}

func newUsageLossReporter(last UsageSnapshot, snapshot func() UsageSnapshot, log *slog.Logger, interval time.Duration, start time.Time) *usageLossReporter {
	if interval <= 0 {
		interval = usageLossInterval
	}
	return &usageLossReporter{last: last, snapshot: snapshot, log: log, interval: interval, start: start}
}

// run takes one reading per interval until ctx ends.
func (r *usageLossReporter) run(ctx context.Context) {
	ticker := time.NewTicker(r.interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
		r.report()
	}
}

// report reads the totals, logs what grew since the previous reading, and
// keeps the reading as the new baseline. The snapshot is read under the lock,
// so a later reading never replaces a newer baseline with an older one.
func (r *usageLossReporter) report() {
	r.mu.Lock()
	defer r.mu.Unlock()
	s := r.snapshot()
	logUsageLoss(r.log, r.last, s, r.interval, r.start)
	r.last = s
}

// logUsageLoss logs the losses between two readings when the dropped or failed
// totals grew.
func logUsageLoss(log *slog.Logger, last, s UsageSnapshot, interval time.Duration, start time.Time) {
	var droppedDelta, failedDelta uint64
	if s.Dropped > last.Dropped {
		droppedDelta = s.Dropped - last.Dropped
	}
	if s.Failed > last.Failed {
		failedDelta = s.Failed - last.Failed
	}
	if droppedDelta != 0 || failedDelta != 0 {
		log.Warn("usage loss",
			"dropped_total", s.Dropped,
			"failed_total", s.Failed,
			"dropped_delta", droppedDelta,
			"failed_delta", failedDelta,
			"interval_seconds", interval.Seconds(),
			"start_time_seconds", start.Unix(),
		)
	}
}

func (u *UsageEmitter) dropUsage() {
	if u == nil || u.worker == nil {
		return
	}
	n := u.worker.dropped.Add(1)
	if n&(n-1) == 0 {
		u.log.Warn("usage event dropped", "dropped_total", n)
	}
}

// Close stops the loss reporter, rejects new waiters, closes the bounded queue,
// and allows the worker's current pipeline (up to two seconds) plus a further
// two-second drain budget to finish. Events still queued after that budget are
// dropped and counted, and events waiting for Redis are tried once more (up to
// two more seconds). Late emissions are counted as dropped instead of racing a
// closed channel. A final loss reading after the drain reports any loss since
// the reporter's last reading. The final totals are in the close log.
func (u *UsageEmitter) Close() {
	if u == nil || u.worker == nil {
		return
	}
	w := u.worker
	w.stopLoss()
	<-w.lossDone
	w.closingOnce.Do(func() { close(w.closing) })
	w.mu.Lock()
	if w.deadline.IsZero() {
		w.deadline = time.Now().Add(2 * time.Second)
		close(w.queue)
	}
	remaining := time.Until(w.deadline)
	w.mu.Unlock()
	timer := time.AfterFunc(remaining, w.cancel)
	<-w.done
	timer.Stop()
	w.cancel()
	// The reporter stopped before the drain, so one final reading reports
	// any loss since its last reading, the drain's included.
	w.loss.report()
	w.closeLog.Do(func() {
		s := u.UsageSnapshot()
		u.log.Info("usage worker closed", "queued", s.Queued, "written_total", s.Written, "failed_total", s.Failed, "dropped_total", s.Dropped)
	})
}
