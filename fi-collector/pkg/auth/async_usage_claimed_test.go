package auth

import (
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

const eventsOrg = "00000000-0000-4000-8000-0000000000e1"

// blockedBufferedEmitter starts a buffered emitter whose worker is held inside
// its first entry until release is closed. Storage mode is set for goldenOrg
// and events mode for eventsOrg.
func blockedBufferedEmitter(t *testing.T, logs *bytes.Buffer) (u *UsageEmitter, rdb *redis.Client, mr *miniredis.Miniredis, release chan struct{}) {
	t.Helper()
	mr = miniredis.RunT(t)
	rdb = redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	setTracingMode(t, rdb, goldenOrg, "storage")
	setTracingMode(t, rdb, eventsOrg, "events")
	u = NewBufferedUsageEmitter(rdb, nil, slog.New(slog.NewJSONHandler(logs, nil)), 0)
	started, release := make(chan struct{}), make(chan struct{})
	u.submit(func() map[string]any {
		close(started)
		<-release
		return nil
	})
	<-started
	return u, rdb, mr, release
}

func assertClaimedWritten(t *testing.T, rdb *redis.Client, mr *miniredis.Miniredis, claim *BilledClaim, dedupKey string) {
	t.Helper()
	got := streamFields(t, rdb)
	if len(got) != 1 || got[0]["event_id"] != billingEventID(dedupKey) || got[0]["event_type"] != "observe_add" || got[0]["amount"] != "10000" {
		t.Fatalf("stream %v, want only the claimed observe_add for %q", got, dedupKey)
	}
	key := claim.KeyPrefix + billingEventID(dedupKey)
	if !mr.Exists(key) || mr.TTL(key) != claim.TTL {
		t.Fatalf("claim exists=%v ttl=%s, want ttl %s", mr.Exists(key), mr.TTL(key), claim.TTL)
	}
	counterKey := ObserveIngestKey(goldenOrg, time.Now().UTC())
	if gotCounter, err := mr.Get(counterKey); err != nil || gotCounter != "10000" {
		t.Fatalf("ingest counter %s = %q (%v), want 10000", counterKey, gotCounter, err)
	}
	if ttl := mr.TTL(counterKey); ttl != observeIngestCounterTTL {
		t.Fatalf("ingest counter %s ttl %s, want %s", counterKey, ttl, observeIngestCounterTTL)
	}
}

// TestBufferedClaimedEventWrittenWhenQueueFull: with the worker's queue full,
// a claimed storage event is written synchronously by its caller (claim and
// XADD together) and never dropped, while unclaimed usage (EmitIngestion, a
// nil claim, an events-mode org) keeps dev's best-effort drop.
func TestBufferedClaimedEventWrittenWhenQueueFull(t *testing.T) {
	var logs bytes.Buffer
	u, rdb, mr, release := blockedBufferedEmitter(t, &logs)
	for i := 0; i < usageQueueSize; i++ {
		u.submit(func() map[string]any { return nil })
	}
	if s := u.UsageSnapshot(); s.Queued != usageQueueSize || s.Dropped != 0 {
		t.Fatalf("queue not full: %+v", s)
	}
	claim := testClaim()

	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-full", claim)
	// Written before the worker is released: the caller wrote it.
	assertClaimedWritten(t, rdb, mr, claim, "trace-full")
	if s := u.UsageSnapshot(); s.Dropped != 0 || s.ClaimedInlineAttempted != 1 || s.ClaimedInlineWritten != 1 || s.Written != 1 || s.Failed != 0 {
		t.Fatalf("after claimed event at full queue: %+v", s)
	}

	u.EmitIngestion(goldenOrg, 1, 3, 10_000, "trace-plain")
	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-nil-claim", nil)
	u.EmitIngestionClaimed(eventsOrg, 1, 3, 10_000, "trace-events", claim)
	if s := u.UsageSnapshot(); s.Dropped != 3 || s.ClaimedInlineAttempted != 1 || s.ClaimedInlineWritten != 1 {
		t.Fatalf("unclaimed usage at full queue must be dropped as on dev: %+v", s)
	}
	if mr.Exists(claim.KeyPrefix + billingEventID("trace-events")) {
		t.Fatal("an events-mode event wrote a claim")
	}

	close(release)
	u.Close()
	assertClaimedWritten(t, rdb, mr, claim, "trace-full")
	if s := u.UsageSnapshot(); s.Dropped != 3 || s.ClaimedInlineAttempted != 1 || s.ClaimedInlineWritten != 1 || s.Written != 1 || s.Failed != 0 {
		t.Fatalf("final snapshot %+v", s)
	}
	if !strings.Contains(logs.String(), `"event":"usage_claimed_inline"`) {
		t.Fatalf("no usage_claimed_inline log: %s", logs.String())
	}
}

// TestBufferedClaimedEventWrittenWhileWorkerClosing: once Close has begun
// (its drain deadline is set while the worker is still busy), a claimed event
// is written synchronously instead of dropped; an unclaimed event is dropped
// as on dev.
func TestBufferedClaimedEventWrittenWhileWorkerClosing(t *testing.T) {
	var logs bytes.Buffer
	u, rdb, mr, release := blockedBufferedEmitter(t, &logs)
	closed := make(chan struct{})
	go func() {
		u.Close()
		close(closed)
	}()
	waitFor(t, func() bool {
		u.worker.mu.RLock()
		defer u.worker.mu.RUnlock()
		return !u.worker.deadline.IsZero()
	})
	claim := testClaim()

	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-closing", claim)
	assertClaimedWritten(t, rdb, mr, claim, "trace-closing")
	u.EmitIngestion(goldenOrg, 1, 3, 10_000, "trace-plain")
	if s := u.UsageSnapshot(); s.Dropped != 1 || s.ClaimedInlineAttempted != 1 || s.ClaimedInlineWritten != 1 || s.Written != 1 {
		t.Fatalf("while closing: %+v", s)
	}

	close(release)
	<-closed
	assertClaimedWritten(t, rdb, mr, claim, "trace-closing")
}

// TestBufferedClaimedEventWrittenAfterClose: after Close returned, a late
// claimed event is written synchronously; a late unclaimed one is dropped.
func TestBufferedClaimedEventWrittenAfterClose(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	setTracingMode(t, rdb, goldenOrg, "storage")
	u := NewBufferedUsageEmitter(rdb, nil, slog.Default(), 0)
	u.Close()
	claim := testClaim()

	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-late", claim)
	u.EmitIngestion(goldenOrg, 1, 3, 10_000, "trace-plain")
	assertClaimedWritten(t, rdb, mr, claim, "trace-late")
	if s := u.UsageSnapshot(); s.Dropped != 1 || s.ClaimedInlineAttempted != 1 || s.ClaimedInlineWritten != 1 || s.Written != 1 || s.Failed != 0 {
		t.Fatalf("after close: %+v", s)
	}
}

// TestBufferedClaimedEventQueuedAtCloseDeadlineIsWritten: a claimed event
// still queued when the close deadline cancelled the worker is written in a
// final transaction, not dropped; an unclaimed one queued with it is dropped
// as on dev.
func TestBufferedClaimedEventQueuedAtCloseDeadlineIsWritten(t *testing.T) {
	var logs bytes.Buffer
	u, rdb, mr, release := blockedBufferedEmitter(t, &logs)
	// Fill the held batch, so the next entries stay queued after it.
	for i := 1; i < usageBatchSize; i++ {
		u.submit(func() map[string]any { return nil })
	}
	claim := testClaim()
	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-queued", claim)
	u.EmitIngestion(goldenOrg, 1, 3, 10_000, "trace-plain")
	if s := u.UsageSnapshot(); s.Queued != usageBatchSize+1 || s.Dropped != 0 || s.ClaimedInlineAttempted != 0 || s.ClaimedInlineWritten != 0 {
		t.Fatalf("before the deadline: %+v", s)
	}
	if n := len(streamFields(t, rdb)); n != 0 {
		t.Fatalf("stream has %d events before the worker ran", n)
	}

	// The close deadline fired while the worker was still busy.
	u.worker.cancel()
	close(release)
	u.Close()

	assertClaimedWritten(t, rdb, mr, claim, "trace-queued")
	if s := u.UsageSnapshot(); s.Dropped != 1 || s.ClaimedInlineAttempted != 1 || s.ClaimedInlineWritten != 1 || s.Written != 1 || s.Failed != 0 {
		t.Fatalf("after the deadline: %+v", s)
	}
}

// TestBufferedClaimedEventInBatchStartedBeforeCloseDeadlineIsWritten: the
// worker checks its context only before it starts a batch. A batch started
// just before the close deadline cancelled the worker still collects the
// claimed events queued behind its first entry; that batch's write must not
// run under the cancelled context, or the claimed events in it are lost.
func TestBufferedClaimedEventInBatchStartedBeforeCloseDeadlineIsWritten(t *testing.T) {
	var logs bytes.Buffer
	u, rdb, mr, release := blockedBufferedEmitter(t, &logs)
	claim := testClaim()
	// The worker is inside its first entry, so this event joins that batch.
	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-in-batch", claim)
	if s := u.UsageSnapshot(); s.Queued != 1 || s.Dropped != 0 || s.Written != 0 {
		t.Fatalf("before the deadline: %+v", s)
	}

	// The close deadline fires after the batch started, before its write.
	u.worker.cancel()
	close(release)
	u.Close()

	assertClaimedWritten(t, rdb, mr, claim, "trace-in-batch")
	if s := u.UsageSnapshot(); s.Dropped != 0 || s.Written != 1 || s.Failed != 0 || s.ClaimedFailedBatch != 0 || s.ClaimedInlineAttempted != 0 {
		t.Fatalf("after the deadline: %+v", s)
	}
}

// claimedLossLines returns the "usage loss" log records carrying reason.
func claimedLossLines(t *testing.T, raw []byte, reason string) []map[string]any {
	t.Helper()
	var out []map[string]any
	for _, line := range bytes.Split(bytes.TrimSpace(raw), []byte("\n")) {
		if len(line) == 0 {
			continue
		}
		var rec map[string]any
		if err := json.Unmarshal(line, &rec); err != nil {
			t.Fatalf("log line is not JSON: %s", line)
		}
		if rec["msg"] == "usage loss" && rec["reason"] == reason {
			out = append(out, rec)
		}
	}
	return out
}

// TestBufferedClaimedWriteFailuresAreReportedAsLossWithReason: with Redis
// refusing every XADD, a claimed event fails on each of its three write
// paths (a worker batch, the caller's synchronous write at a full queue, the
// write of claimed events still queued at the close deadline). Each failure
// is counted as failed and under its own reason, and the loss reporter logs a
// "usage loss" line for each reason, from its final reading at Close and,
// once it has stopped, when a late claimed write fails.
func TestBufferedClaimedWriteFailuresAreReportedAsLossWithReason(t *testing.T) {
	var logs bytes.Buffer
	u, rdb, mr, release := blockedBufferedEmitter(t, &logs)
	// A string at the stream key makes every XADD fail with WRONGTYPE.
	if err := mr.Set(usageStreamKey, "not-a-stream"); err != nil {
		t.Fatal(err)
	}
	if err := rdb.XAdd(context.Background(), &redis.XAddArgs{Stream: usageStreamKey, Values: map[string]any{"probe": "1"}}).Err(); err == nil || !strings.Contains(err.Error(), "WRONGTYPE") {
		t.Fatalf("XADD on a string key: err=%v, want WRONGTYPE", err)
	}
	claim := testClaim()

	// Joins the held batch: the worker batch path.
	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-batch", claim)
	// Fill the held batch, so the next claimed event stays queued past it:
	// the close deadline path.
	for i := 2; i < usageBatchSize; i++ {
		u.submit(func() map[string]any { return nil })
	}
	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-close", claim)
	// Fill the queue, so the next claimed event is written by its caller.
	for u.UsageSnapshot().Queued < usageQueueSize {
		u.submit(func() map[string]any { return nil })
	}
	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-inline", claim)
	if s := u.UsageSnapshot(); s.Failed != 1 || s.ClaimedFailedInline != 1 || s.ClaimedInlineAttempted != 1 || s.ClaimedInlineWritten != 0 || s.Dropped != 0 {
		t.Fatalf("after the synchronous write: %+v", s)
	}

	// The close deadline fires while the worker is inside the held batch.
	u.worker.cancel()
	close(release)
	u.Close()

	s := u.UsageSnapshot()
	if s.Written != 0 || s.Failed != 3 || s.ClaimedFailedBatch != 1 || s.ClaimedFailedInline != 1 || s.ClaimedFailedClose != 1 ||
		s.ClaimedInlineAttempted != 2 || s.ClaimedInlineWritten != 0 {
		t.Fatalf("after Close: %+v", s)
	}
	raw := bytes.Clone(logs.Bytes())
	for _, reason := range []string{"claimed_batch_write_failed", "claimed_inline_write_failed", "claimed_close_write_failed"} {
		got := claimedLossLines(t, raw, reason)
		if len(got) != 1 || got[0]["claimed_failed_delta"] != float64(1) || got[0]["claimed_failed_total"] != float64(1) || got[0]["level"] != "WARN" {
			t.Errorf("reason %s: usage loss lines %v, want one with delta 1", reason, got)
		}
	}

	// After Close the reporter has stopped: a late claimed failure is
	// reported when it happens.
	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-late", claim)
	got := claimedLossLines(t, logs.Bytes(), "claimed_inline_write_failed")
	if len(got) != 2 || got[1]["claimed_failed_delta"] != float64(1) || got[1]["claimed_failed_total"] != float64(2) {
		t.Fatalf("late claimed failure: usage loss lines %v", got)
	}
}

// refuseUsageXAdds stores a string at the usage stream key, so every XADD
// fails with WRONGTYPE while the rest of Redis answers.
func refuseUsageXAdds(t *testing.T, rdb *redis.Client, mr *miniredis.Miniredis) {
	t.Helper()
	if err := mr.Set(usageStreamKey, "not-a-stream"); err != nil {
		t.Fatal(err)
	}
	if err := rdb.XAdd(context.Background(), &redis.XAddArgs{Stream: usageStreamKey, Values: map[string]any{"probe": "1"}}).Err(); err == nil || !strings.Contains(err.Error(), "WRONGTYPE") {
		t.Fatalf("XADD on a string key: err=%v, want WRONGTYPE", err)
	}
}

// usageLossLines returns every "usage loss" log record.
func usageLossLines(t *testing.T, raw []byte) []map[string]any {
	t.Helper()
	var out []map[string]any
	for _, line := range bytes.Split(bytes.TrimSpace(raw), []byte("\n")) {
		if len(line) == 0 {
			continue
		}
		var rec map[string]any
		if err := json.Unmarshal(line, &rec); err != nil {
			t.Fatalf("log line is not JSON: %s", line)
		}
		if rec["msg"] == "usage loss" {
			out = append(out, rec)
		}
	}
	return out
}

// TestClaimedStorageBatchWriteFailuresAreReportedAsLossWithReason: a claimed
// storage record of EmitStorageBatch (the deferred drain path) that Redis
// refuses is a loss like a claimed event on the worker's paths: counted in
// Failed and reported by the loss reporter under
// claimed_storage_batch_write_failed, at its final reading at Close and, once
// it has stopped, when a later claimed record fails. An unclaimed record in
// the same failed batch and a zero-amount claimed record (nothing written)
// are not counted.
func TestClaimedStorageBatchWriteFailuresAreReportedAsLossWithReason(t *testing.T) {
	var logs bytes.Buffer
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	u := NewBufferedUsageEmitter(rdb, nil, slog.New(slog.NewJSONHandler(&logs, nil)), 0)
	refuseUsageXAdds(t, rdb, mr)
	claim := testClaim()
	zero := goldenProps(BasisRawShadow, false)
	zero.RawBytes = 0

	res := u.EmitStorageBatch(context.Background(), []StorageUsageRecord{
		{OrgID: goldenOrg, DedupKey: "trace-claimed", AcceptedAt: goldenAt, Properties: goldenProps(BasisDedupedStorage, true), Claim: claim},
		{OrgID: goldenOrg, DedupKey: "trace-unclaimed", AcceptedAt: goldenAt, Properties: goldenProps(BasisDedupedStorage, true)},
		{OrgID: goldenOrg, DedupKey: "trace-zero", AcceptedAt: goldenAt, Properties: zero, Claim: claim},
	})
	if res[0].Err == nil || res[1].Err == nil || res[2].Err != nil {
		t.Fatalf("results %+v: want the two XADDs refused and the zero-amount record writing nothing", res)
	}
	if s := u.UsageSnapshot(); s.Failed != 1 || s.Written != 0 || s.Dropped != 0 {
		t.Fatalf("after the failed batch: %+v, want only the claimed record failed", s)
	}

	u.Close()
	raw := bytes.Clone(logs.Bytes())
	got := claimedLossLines(t, raw, "claimed_storage_batch_write_failed")
	if len(got) != 1 || got[0]["claimed_failed_delta"] != float64(1) || got[0]["claimed_failed_total"] != float64(1) || got[0]["level"] != "WARN" {
		t.Fatalf("usage loss lines %v, want one with delta 1", got)
	}
	var aggregate int
	for _, rec := range usageLossLines(t, raw) {
		if rec["reason"] == nil {
			aggregate++
			if rec["failed_delta"] != float64(1) || rec["failed_total"] != float64(1) {
				t.Fatalf("aggregate usage loss line %v, want failed delta 1", rec)
			}
		}
	}
	if aggregate != 1 {
		t.Fatalf("%d aggregate usage loss lines, want 1", aggregate)
	}

	// After Close the reporter has stopped: a later claimed failure is
	// reported when it happens.
	u.EmitStorageBatch(context.Background(), []StorageUsageRecord{
		{OrgID: goldenOrg, DedupKey: "trace-late", AcceptedAt: goldenAt, Properties: goldenProps(BasisDedupedStorage, true), Claim: claim},
	})
	got = claimedLossLines(t, logs.Bytes(), "claimed_storage_batch_write_failed")
	if len(got) != 2 || got[1]["claimed_failed_delta"] != float64(1) || got[1]["claimed_failed_total"] != float64(2) {
		t.Fatalf("late claimed storage failure: usage loss lines %v", got)
	}
}

// TestUnbufferedClaimedWriteFailuresAreReportedAsLoss: with no buffered
// worker there is no loss reporter, so a claimed event whose synchronous write
// fails (EmitIngestionClaimed) and a claimed storage record that fails
// (EmitStorageBatch) are each logged at once as a "usage loss" line with
// their reason. An unclaimed event that fails keeps dev's behaviour: logged
// as an emit failure, not reported as a claimed loss.
func TestUnbufferedClaimedWriteFailuresAreReportedAsLoss(t *testing.T) {
	var logs bytes.Buffer
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	setTracingMode(t, rdb, goldenOrg, "storage")
	u := NewUsageEmitter(rdb, nil, slog.New(slog.NewJSONHandler(&logs, nil)), 0)
	refuseUsageXAdds(t, rdb, mr)
	claim := testClaim()

	u.EmitIngestion(goldenOrg, 1, 3, 10_000, "trace-unclaimed")
	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-nil-claim", nil)
	if got := usageLossLines(t, logs.Bytes()); len(got) != 0 {
		t.Fatalf("unclaimed failures reported as claimed losses: %v", got)
	}
	if !strings.Contains(logs.String(), "usage event emit failed") {
		t.Fatalf("an unclaimed failure must still be logged as on dev: %s", logs.String())
	}

	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-claimed", claim)
	got := claimedLossLines(t, logs.Bytes(), "claimed_unbuffered_write_failed")
	if len(got) != 1 || got[0]["claimed_failed_delta"] != float64(1) || got[0]["claimed_failed_total"] != float64(1) || got[0]["level"] != "WARN" {
		t.Fatalf("unbuffered claimed failure: usage loss lines %v, want one with delta 1", got)
	}

	u.EmitStorageBatch(context.Background(), []StorageUsageRecord{
		{OrgID: goldenOrg, DedupKey: "trace-storage", AcceptedAt: goldenAt, Properties: goldenProps(BasisDedupedStorage, true), Claim: claim},
	})
	got = claimedLossLines(t, logs.Bytes(), "claimed_storage_batch_write_failed")
	if len(got) != 1 || got[0]["claimed_failed_delta"] != float64(1) || got[0]["claimed_failed_total"] != float64(1) {
		t.Fatalf("unbuffered claimed storage failure: usage loss lines %v, want one with delta 1", got)
	}
}

func waitFor(t *testing.T, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			t.Fatal("condition not reached")
		}
		time.Sleep(time.Millisecond)
	}
}
