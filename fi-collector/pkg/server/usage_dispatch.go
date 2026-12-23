package server

import (
	"context"
	"sync/atomic"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
)

const (
	// usageJobBudget bounds one usage job's Redis round trip (all of its
	// records together), as dev bounds one EmitIngestion call.
	usageJobBudget = 2 * time.Second
	// usageShutdownWait is how long shutdown waits for the usage workers
	// before it emits the jobs still queued itself.
	usageShutdownWait = 10 * time.Second
	// usageShutdownDrain bounds that emission: shutdown starts no queued job
	// after it, and counts the claimed records of the jobs still queued as
	// lost (claimed_shutdown_undrained). A job it started keeps its own
	// budgets (usageJobBudget, usageCommitBudget).
	usageShutdownDrain = 3 * time.Second
	// usageShutdownJoin is how much longer, after usageShutdownDrain,
	// shutdown waits for the jobs the workers are still writing; the
	// claimed records of a job whose events are still unwritten then are
	// counted as lost (claimed_shutdown_inflight). The whole stop takes at
	// most usageShutdownWait + usageShutdownDrain + usageShutdownJoin (16 s),
	// or one inline job's budgets past the drain when that is longer. It
	// starts after the bounded listener stop and final drain
	// (Config.ShutdownDrainTimeout, 5 s by default) and is not bounded by
	// them. With those and the usage emitter's Close (about 6 s), a stop with
	// the trajectory store on takes about ShutdownDrainTimeout + 22 s, before
	// dead-letter writes and the Error Feed shutdown. That fits neither the
	// 10 s stop grace of Docker and supervisord nor the Helm chart's
	// defaults: the chart sets the drain to 20 s, so the stop takes about
	// 42 s against the 35 s left of its 45 s grace after the 10 s preStop
	// sleep. With the store on, operators must raise
	// fiCollector.terminationGracePeriodSeconds, and pin
	// FI_SHUTDOWN_DRAIN_TIMEOUT in fiCollector.extraEnv (the chart derives
	// the drain from the grace, so a larger grace alone also lengthens the
	// drain). Otherwise a SIGKILL can land before abandonUsage counts the
	// claimed loss.
	usageShutdownJoin = 3 * time.Second
	// usageCommitBudget bounds the seen-store commit after a job's events.
	usageCommitBudget = time.Second
)

// usageCounters count the deferred usage path since start (UsageStats).
type usageCounters struct {
	jobs     atomic.Int64 // usage jobs run
	records  atomic.Int64 // storage events attempted
	failed   atomic.Int64 // storage events not written (items unrecorded)
	notFirst atomic.Int64 // written events whose event_id was already claimed
}

// UsageStats is the deferred usage path in the /healthz ingest section: the
// queue of usage jobs waiting for a worker, and what the jobs did.
type UsageStats struct {
	QueueDepth      int   `json:"queue_depth"`
	QueueCapacity   int   `json:"queue_capacity"`
	WorkersRunning  bool  `json:"workers_running"`
	InlineJobs      int64 `json:"inline_jobs"` // run on the drain because the queue was full
	Jobs            int64 `json:"jobs"`
	Records         int64 `json:"records"`
	RecordsFailed   int64 `json:"records_failed"`
	RecordsNotFirst int64 `json:"records_not_first"`
}

// UsageStats reports the deferred usage path.
func (s *Server) UsageStats() UsageStats {
	return UsageStats{
		QueueDepth: len(s.usageCh), QueueCapacity: cap(s.usageCh), WorkersRunning: s.usageRunning.Load(),
		InlineJobs: s.usageInline.Load(), Jobs: s.usageCount.jobs.Load(), Records: s.usageCount.records.Load(),
		RecordsFailed: s.usageCount.failed.Load(), RecordsNotFirst: s.usageCount.notFirst.Load(),
	}
}

// usageJob is one drain's deferred (storage-mode) usage, built once the drain
// knows how its spans were stored.
type usageJob struct {
	usages []*pendingUsage
	// fallback: the drain's extracted spans were stored inline (items insert
	// failed, gate closed, or pointer batch refused and resent), or an
	// unattributed row was not confirmed stored. Every record bills raw.
	fallback bool
	// fallbackOrgs: organisations with at least one unconfirmed span row in
	// this drain; only those organisations' records bill raw_fallback.
	fallbackOrgs map[string]struct{}
	// itemsStored: the drain's items are in trajectory_items with
	// persisted_at = stamp, so they may be recorded in the seen store.
	itemsStored bool
	stamp       time.Time
}

// settleUsage bills and records the drain's deduplicated requests. Requests
// that are not billed on stored bytes (events-mode orgs, billed at request
// time, and unauthenticated requests) have their items recorded at once.
// Storage-mode requests become one usage job; their items are recorded only
// after their events were written.
func (s *Server) settleUsage(ctx context.Context, usages []*pendingUsage, fallback bool, fallbackOrgs map[string]struct{}, itemsStored bool, stamp time.Time) {
	if len(usages) == 0 {
		return
	}
	var now []trajectory.Item
	job := usageJob{fallback: fallback, fallbackOrgs: fallbackOrgs, itemsStored: itemsStored, stamp: stamp}
	for _, u := range usages {
		if u == nil {
			continue
		}
		if u.kind != usageDeferred {
			if itemsStored {
				now = append(now, u.items...)
			}
			continue
		}
		job.usages = append(job.usages, u)
	}
	if len(now) > 0 {
		// Recorded in the generation of the persisted_at stamp the rows
		// carry, not the time the insert returned.
		s.trajSeen.MarkCommittedAt(ctx, now, stamp)
	}
	if len(job.usages) > 0 {
		s.dispatchUsage(job)
	}
}

// dispatchUsage hands job to a usage worker without blocking the drain. With
// no worker running (Run not started, or stopped) or a full queue, the job is
// emitted inline; it is never dropped.
func (s *Server) dispatchUsage(job usageJob) {
	if !s.usageRunning.Load() {
		s.runUsageJob(job, nil)
		return
	}
	select {
	case s.usageCh <- job:
	default:
		n := s.usageInline.Add(1)
		s.log.Warn("usage queue full; emitting this drain's usage inline",
			"event", "usage_emit_inline", "queue_depth", cap(s.usageCh), "inline_total", n)
		s.runUsageJob(job, nil)
	}
}

// runUsageJob writes the job's events, then records the items of each
// request whose event was written. A request whose event was not written
// records nothing, so later requests write and bill its items again (an
// over-bill, never an under-bill). A request whose event is a duplicate of
// an earlier one for its event_id (the consumer keeps only the first)
// records its items as unbilled, which records nothing. emitted, when not
// nil, is called once the job's events are written or have failed (the
// emitter has then counted any claimed record it could not write).
func (s *Server) runUsageJob(job usageJob, emitted func()) {
	start := time.Now()
	written := make([]bool, len(job.usages))
	first := make([]bool, len(job.usages))
	failed, notFirst := 0, 0

	ctx, cancel := context.WithTimeout(context.Background(), usageJobBudget)
	se, ok := s.usage.(StorageUsageEmitter)
	if !ok {
		// No storage emitter (self-hosted, or a test double): dev's event,
		// raw bytes. Nothing is billed on stored bytes, so nothing can be
		// credited unbilled.
		for i, u := range job.usages {
			s.usage.EmitIngestion(u.orgID, u.traceCount, u.spanCount, u.rawBytes, u.dedupKey)
			written[i], first[i] = true, true
		}
	} else {
		forceRaw := false
		if sw, ok := s.usage.(BillRawSwitch); ok {
			forceRaw = sw.BillRawForced(ctx)
		}
		billDeduped := s.trajCfg.BillsDedupedBytes()
		// Every single-trace event claims its event_id, whether or not it
		// has items to record and whatever the seen store's Redis budget: a
		// later chunk of the same trace must find the claim even when this
		// one stored nothing new. The claim is written in the same
		// transaction as the event, so an event is never written unclaimed.
		recs := make([]auth.StorageUsageRecord, len(job.usages))
		for i, u := range job.usages {
			recFallback := job.fallback
			if !recFallback && len(job.fallbackOrgs) > 0 {
				_, recFallback = job.fallbackOrgs[u.orgID]
			}
			recs[i] = auth.StorageUsageRecord{
				OrgID:      u.orgID,
				DedupKey:   u.dedupKey,
				AcceptedAt: u.acceptedAt,
				Properties: storageProperties(u, recFallback, billDeduped, forceRaw),
			}
			if u.dedupKey != "" {
				recs[i].Claim = billedClaim()
			}
		}
		// A claimed record the emitter could not write is also reported by
		// the emitter as a usage loss (claimed_storage_batch_write_failed).
		results := se.EmitStorageBatch(ctx, recs)
		for i := range job.usages {
			if i >= len(results) || results[i].Err != nil {
				failed++
				continue
			}
			written[i] = true
			first[i] = results[i].FirstBilled
			if !first[i] {
				notFirst++
			}
		}
	}
	cancel()
	if emitted != nil {
		emitted()
	}
	s.usageCount.jobs.Add(1)
	s.usageCount.records.Add(int64(len(job.usages)))
	s.usageCount.failed.Add(int64(failed))
	s.usageCount.notFirst.Add(int64(notFirst))

	if job.itemsStored {
		var commit []trajectory.Item
		for i, u := range job.usages {
			if !written[i] {
				continue
			}
			for _, it := range u.items {
				if !first[i] {
					it.Commit.Unbilled = true
				}
				commit = append(commit, it)
			}
		}
		if len(commit) > 0 {
			cctx, ccancel := context.WithTimeout(context.Background(), usageCommitBudget)
			s.trajSeen.MarkCommittedAt(cctx, commit, job.stamp)
			ccancel()
		}
	}

	ms := time.Since(start).Milliseconds()
	if failed > 0 {
		s.log.Warn("usage events not written; their items stay unrecorded and are billed again later",
			"event", "trajectory_drain_usage_emit_ms", "ms", ms, "records", len(job.usages), "failed", failed)
		return
	}
	s.log.Debug("usage job emitted", "event", "trajectory_drain_usage_emit_ms", "ms", ms, "records", len(job.usages), "not_first", notFirst)
}

// startUsageWorkers starts the usage workers (once).
func (s *Server) startUsageWorkers() {
	if !s.usageRunning.CompareAndSwap(false, true) {
		return
	}
	for range s.cfg.UsageWorkers {
		s.usageWG.Add(1)
		go s.usageWorker()
	}
}

func (s *Server) usageWorker() {
	defer s.usageWG.Done()
	for {
		select {
		case job := <-s.usageCh:
			s.runWorkerUsageJob(job)
		case <-s.usageStop:
			for {
				select {
				case job := <-s.usageCh:
					s.runWorkerUsageJob(job)
				default:
					return
				}
			}
		}
	}
}

// usageFlight is a job a usage worker is writing: its storage records and
// how many of them claim their event_id.
type usageFlight struct {
	records, claimed int
}

// usageClaimed is how many of job's records claim their event_id: those
// with a single-trace key, written by a storage emitter (runUsageJob). Other
// records are unclaimed best-effort usage, as on dev.
func (s *Server) usageClaimed(job usageJob) int {
	if _, ok := s.usage.(StorageUsageEmitter); !ok {
		return 0
	}
	n := 0
	for _, u := range job.usages {
		if u.dedupKey != "" {
			n++
		}
	}
	return n
}

// runWorkerUsageJob runs a job a worker took from the queue, tracked as in
// flight until its events are written or failed. Once shutdown has given up
// (usageAbandoned) the job is not started: it is counted as undrained. The
// check and the registration share usageFlightMu with abandonUsage, so every
// job taken from the queue is either run and tracked or counted, once.
func (s *Server) runWorkerUsageJob(job usageJob) {
	f := &usageFlight{records: len(job.usages), claimed: s.usageClaimed(job)}
	s.usageFlightMu.Lock()
	if s.usageAbandoned {
		s.usageFlightMu.Unlock()
		s.noteUsageShutdownLoss(usageLossUndrained, 1, f.records, f.claimed)
		return
	}
	if s.usageFlight == nil {
		s.usageFlight = make(map[*usageFlight]struct{})
	}
	s.usageFlight[f] = struct{}{}
	s.usageFlightMu.Unlock()
	s.runUsageJob(job, func() {
		s.usageFlightMu.Lock()
		delete(s.usageFlight, f)
		s.usageFlightMu.Unlock()
	})
}

const (
	usageLossInflight  = "claimed_shutdown_inflight"
	usageLossUndrained = "claimed_shutdown_undrained"
)

// noteUsageShutdownLoss reports jobs shutdown gave up: their claimed records
// go to the emitter's loss reporter under reason (reported at the latest by
// its Close), and the warning carries every count, unclaimed records
// included (those keep dev's best-effort accounting and are not counted as
// a claimed loss). An emitter without ShutdownUsageLoss has no loss
// reporter for them, so the warning is then the "usage loss" line itself.
func (s *Server) noteUsageShutdownLoss(reason string, jobs, records, claimed int) {
	if jobs == 0 {
		return
	}
	msg := "usage jobs abandoned at shutdown"
	if sl, ok := s.usage.(ShutdownUsageLoss); ok {
		switch reason {
		case usageLossInflight:
			sl.NoteClaimedShutdownInflight(uint64(claimed))
		case usageLossUndrained:
			sl.NoteClaimedShutdownUndrained(uint64(claimed))
		}
	} else if claimed > 0 {
		msg = "usage loss"
	}
	s.log.Warn(msg, "event", "usage_shutdown_abandoned", "reason", reason,
		"jobs", jobs, "records", records, "claimed", claimed)
}

// abandonUsage stops workers starting queued jobs, then counts as lost the
// jobs still being written (inflight) and those still queued (undrained).
// A job whose events are written after this was still counted: an
// over-report, never a silent loss.
func (s *Server) abandonUsage() {
	var inflight, inRecords, inClaimed int
	s.usageFlightMu.Lock()
	s.usageAbandoned = true
	for f := range s.usageFlight {
		inflight++
		inRecords += f.records
		inClaimed += f.claimed
	}
	clear(s.usageFlight)
	s.usageFlightMu.Unlock()
	s.noteUsageShutdownLoss(usageLossInflight, inflight, inRecords, inClaimed)

	var queued, qRecords, qClaimed int
queue:
	for {
		select {
		case job := <-s.usageCh:
			queued++
			qRecords += len(job.usages)
			qClaimed += s.usageClaimed(job)
		default:
			break queue
		}
	}
	s.noteUsageShutdownLoss(usageLossUndrained, queued, qRecords, qClaimed)
}

// stopUsageWorkers runs after the final drain: no drain sends a job any
// more. It stops the workers (they first empty the queue) and waits for them
// up to wait. If they are still busy it emits the queued jobs itself, but
// starts none after drain; then waits up to join more for the jobs the
// workers are writing. Whatever is then still unwritten (a job in flight) or
// unstarted (a job still queued) is counted as a claimed usage loss with its
// reason (abandonUsage) before it returns, so the emitter's Close reports it.
// The channel is never closed, so a late send cannot panic; dispatchUsage
// emits inline once the workers are stopped.
func (s *Server) stopUsageWorkers(wait, drain, join time.Duration) {
	if !s.usageRunning.CompareAndSwap(true, false) {
		s.emitQueuedUsage(time.Time{})
		return
	}
	close(s.usageStop)
	done := make(chan struct{})
	go func() {
		s.usageWG.Wait()
		close(done)
	}()
	select {
	case <-done:
		// Every worker has returned; a job a late dispatch queued meanwhile
		// is emitted here, as before.
		s.emitQueuedUsage(time.Time{})
		return
	case <-time.After(wait):
	}
	s.log.Warn("usage workers still busy at shutdown; emitting the queued usage inline",
		"event", "usage_shutdown_timeout", "wait", wait.String())
	start := time.Now()
	s.emitQueuedUsage(start.Add(drain))
	remaining := time.Until(start.Add(drain + join))
	if remaining > 0 {
		t := time.NewTimer(remaining)
		select {
		case <-done:
		case <-t.C:
		}
		t.Stop()
	}
	// Workers that returned have settled every job they took, so this
	// counts only what is still unwritten or unstarted.
	s.abandonUsage()
}

// emitQueuedUsage runs the jobs still queued on the calling goroutine,
// starting none at or after deadline (zero: no deadline). Jobs left queued
// are counted by abandonUsage.
func (s *Server) emitQueuedUsage(deadline time.Time) {
	n := 0
	defer func() {
		if n > 0 {
			s.log.Warn("emitted queued usage jobs inline at shutdown", "event", "usage_shutdown_inline", "jobs", n)
		}
	}()
	for deadline.IsZero() || time.Now().Before(deadline) {
		select {
		case job := <-s.usageCh:
			s.runUsageJob(job, nil)
			n++
		default:
			return
		}
	}
}
