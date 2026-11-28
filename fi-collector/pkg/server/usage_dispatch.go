package server

import (
	"context"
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
	// usageCommitBudget bounds the seen-store commit after a job's events.
	usageCommitBudget = time.Second
)

// usageJob is one drain's deferred (storage-mode) usage, built once the drain
// knows how its spans were stored.
type usageJob struct {
	usages []*pendingUsage
	// fallback: the drain's extracted spans were stored inline (items insert
	// failed, gate closed, pointer batch refused and resent, or a pointer row
	// dead-lettered as its inline copy). Every record bills raw.
	fallback bool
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
func (s *Server) settleUsage(ctx context.Context, usages []*pendingUsage, fallback, itemsStored bool, stamp time.Time) {
	if len(usages) == 0 {
		return
	}
	var now []trajectory.Item
	job := usageJob{fallback: fallback, itemsStored: itemsStored, stamp: stamp}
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
		s.runUsageJob(job)
		return
	}
	select {
	case s.usageCh <- job:
	default:
		n := s.usageInline.Add(1)
		s.log.Warn("usage queue full; emitting this drain's usage inline",
			"event", "usage_emit_inline", "queue_depth", cap(s.usageCh), "inline_total", n)
		s.runUsageJob(job)
	}
}

// runUsageJob writes the job's events, then records the items of each
// request whose event was written. A request whose event was not written
// records nothing, so later requests write and bill its items again (an
// over-bill, never an under-bill). A request whose event is a duplicate of
// an earlier one for its event_id (the consumer keeps only the first)
// records its items as unbilled, which records nothing.
func (s *Server) runUsageJob(job usageJob) {
	start := time.Now()
	written := make([]bool, len(job.usages))
	first := make([]bool, len(job.usages))
	failed := 0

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
		// has items to record: a later chunk of the same trace must find the
		// claim even when this one stored nothing new.
		claims := s.trajSeen.ClaimsWritable(ctx)
		recs := make([]auth.StorageUsageRecord, len(job.usages))
		for i, u := range job.usages {
			recs[i] = auth.StorageUsageRecord{
				OrgID:      u.orgID,
				DedupKey:   u.dedupKey,
				AcceptedAt: u.acceptedAt,
				Properties: storageProperties(u, job.fallback, billDeduped, forceRaw),
			}
			if claims && u.dedupKey != "" {
				w, reads, exp := trajectory.BilledClaimKeys(s.trajSeen.Now())
				recs[i].Claim = &auth.BilledClaim{WriteKey: w, ReadKeys: reads, ExpireAt: exp}
			}
		}
		results := se.EmitStorageBatch(ctx, recs)
		for i := range job.usages {
			if i >= len(results) || results[i].Err != nil {
				failed++
				continue
			}
			written[i] = true
			// A single-trace event whose claim could not be made may be a
			// duplicate: its items are recorded as unbilled.
			first[i] = results[i].FirstBilled && (recs[i].Claim != nil || job.usages[i].dedupKey == "")
		}
	}
	cancel()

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
	s.log.Debug("usage job emitted", "event", "trajectory_drain_usage_emit_ms", "ms", ms, "records", len(job.usages))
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
			s.runUsageJob(job)
		case <-s.usageStop:
			for {
				select {
				case job := <-s.usageCh:
					s.runUsageJob(job)
				default:
					return
				}
			}
		}
	}
}

// stopUsageWorkers runs after the final drain: no drain sends a job any
// more. It stops the workers (they first empty the queue), waits for them up
// to wait, then emits whatever is still queued itself. The channel is never
// closed, so a late send cannot panic; dispatchUsage emits inline once the
// workers are stopped.
func (s *Server) stopUsageWorkers(wait time.Duration) {
	if s.usageRunning.CompareAndSwap(true, false) {
		close(s.usageStop)
		done := make(chan struct{})
		go func() {
			s.usageWG.Wait()
			close(done)
		}()
		select {
		case <-done:
		case <-time.After(wait):
			s.log.Warn("usage workers still busy at shutdown; emitting the queued usage inline",
				"event", "usage_shutdown_timeout", "wait", wait.String())
		}
	}
	n := 0
	for {
		select {
		case job := <-s.usageCh:
			s.runUsageJob(job)
			n++
		default:
			if n > 0 {
				s.log.Warn("emitted queued usage jobs inline at shutdown", "event", "usage_shutdown_inline", "jobs", n)
			}
			return
		}
	}
}
