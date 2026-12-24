package batch

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

const (
	diskRetention = 24 * time.Hour
	diskRoom      = 1 << 20
	diskBlock     = statedir.BlockBytes
)

// startOnDisk is a gateway that keeps its batches in the folder path. A second
// one started on the same folder finds it as a kill of the first left it.
func startOnDisk(t *testing.T, path string, maxBytes int64, run BatchHandler) *Processor {
	t.Helper()
	store, err := OpenDiskStore(statedir.Share{Path: path, MaxBytes: maxBytes}, diskRetention)
	if err != nil {
		t.Fatal(err)
	}
	p := NewProcessor(run, WithDiskStore(store), WithRetention(diskRetention))
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), sharedWait)
		defer cancel()
		if err := p.Drain(ctx); err != nil {
			t.Error(err)
		}
	})
	return p
}

func neverRun(t *testing.T) BatchHandler {
	return func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		t.Error("an item ran after the restart")
		return successHandler(ctx, req)
	}
}

func onDiskRecord(t *testing.T, path, id string) (rec sharedRecord) {
	t.Helper()
	f, err := os.Open(filepath.Join(path, id+diskBatchSuffix))
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	raw, _, err := lastRecord(f)
	if err != nil {
		t.Fatal(err)
	}
	if rec, err = decodeRecord(raw); err != nil {
		t.Fatal(err)
	}
	return rec
}

// awaitStoredEnd waits until p's store answers with the end of the batch, which
// is then on the disk too.
func awaitStoredEnd(t *testing.T, p *Processor, id string) {
	t.Helper()
	waitFor(t, "the end of the batch in the store", func() bool {
		stored, found, _ := p.disk.Record(id)
		var rec sharedRecord
		return found && json.Unmarshal(stored.Record, &rec) == nil && rec.CompletedAt != nil
	})
}

// itemStatuses are sorted: the items of a batch start in any order.
func itemStatuses(b *Batch) (statuses []string) {
	for _, r := range b.GetResults() {
		statuses = append(statuses, r.Status)
	}
	slices.Sort(statuses)
	return statuses
}

func pricedItem(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
	return &models.ChatCompletionResponse{ID: "item", Model: "gpt-4o-mini"}, map[string]string{"cost": "0.001", "cost_known": "true", "billable": "true", MetaRequestID: "req-1"}, nil
}

func TestAFinishedBatchReadsTheSameAfterAKill(t *testing.T) {
	path := t.TempDir()
	before := startOnDisk(t, path, diskRoom, pricedItem)
	id := submitShared(t, before, 3).ID
	awaitStoredEnd(t, before, id)
	want := marshalledShared(t, readShared(t, before, id).Snapshot())

	after := startOnDisk(t, path, diskRoom, neverRun(t))
	got := readShared(t, after, id)
	if s := marshalledShared(t, got.Snapshot()); s != want {
		t.Errorf("after the restart:\n%s\nbefore:\n%s", s, want)
	}
	if s := got.Summary(); s.Completed != 3 || s.Failed != 0 {
		t.Errorf("summary after the restart = %+v", s)
	}
	rows, err := after.ListFor(sharedOrg)
	if err != nil || len(rows) != 1 || rows[0].ID != id || rows[0].Status != "completed" {
		t.Errorf("the listing after the restart = %+v, %v", rows, err)
	}
	if _, err := after.GetFor(id, "org-b"); !errors.Is(err, ErrNotFound) {
		t.Errorf("another organization: %v, want ErrNotFound", err)
	}
	if rows, _ := after.ListFor("org-b"); len(rows) != 0 {
		t.Errorf("another organization lists %+v", rows)
	}
}

func TestABatchThatAKillCutKeepsTheResultsItHad(t *testing.T) {
	path := t.TempDir()
	gate := newItemGate()
	before := startOnDisk(t, path, diskRoom, gate.run)
	id := submitShared(t, before, 3).ID
	gate.awaitArrival(t, "the first item")
	gate.letOneThrough(t)
	gate.awaitArrival(t, "the second item")
	waitFor(t, "the first result on the disk", func() bool { return onDiskRecord(t, path, id).Counts.Completed == 1 })

	// The kill came while a line was being written.
	f, err := os.OpenFile(filepath.Join(path, id+diskBatchSuffix), os.O_APPEND|os.O_WRONLY, 0)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.WriteString(`{"results":{"1":{"index":1,"sta`); err != nil {
		t.Fatal(err)
	}
	f.Close()

	var first string
	for _, when := range []string{"the first restart", "the second restart"} {
		b := readShared(t, startOnDisk(t, path, diskRoom, neverRun(t)), id)
		if b.Status != "failed" || b.ErrorCode != OwnerLost {
			t.Errorf("%s: %s %q, want failed %q", when, b.Status, b.ErrorCode, OwnerLost)
		}
		if got := itemStatuses(b); !reflect.DeepEqual(got, []string{"pending", "pending", "success"}) {
			t.Errorf("%s: items %v", when, got)
		}
		if b.ExpiresAt == nil || time.Until(*b.ExpiresAt) < diskRetention-time.Minute {
			t.Errorf("%s: expires %v", when, b.ExpiresAt)
		}
		if first == "" {
			first = marshalledShared(t, b.Snapshot())
		} else if again := marshalledShared(t, b.Snapshot()); again != first {
			t.Errorf("%s:\n%s\nthe first:\n%s", when, again, first)
		}
	}
}

func TestANormalStopStoresTheItemsThatWereRunning(t *testing.T) {
	path := t.TempDir()
	gate := newItemGate()
	before := startOnDisk(t, path, diskRoom, gate.run)
	id := submitShared(t, before, 3).ID
	gate.awaitArrival(t, "the first item")
	gate.letOneThrough(t)
	gate.awaitArrival(t, "the second item")
	ctx, cancel := context.WithTimeout(context.Background(), sharedWait)
	defer cancel()
	if err := before.Drain(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := before.SubmitFor(makeRequests(1), 1, "", sharedCaller); !errors.Is(err, ErrStateUnavailable) {
		t.Errorf("a submit while the gateway stops: %v, want ErrStateUnavailable", err)
	}

	b := readShared(t, startOnDisk(t, path, diskRoom, neverRun(t)), id)
	if b.Status != "failed" || b.ErrorCode != OwnerLost || b.CompletedAt == nil {
		t.Errorf("after the restart: %s %q, completed %v", b.Status, b.ErrorCode, b.CompletedAt)
	}
	if got := itemStatuses(b); !reflect.DeepEqual(got, []string{"cancelled", "error", "success"}) {
		t.Errorf("items after the restart: %v", got)
	}
	if s := b.Summary(); s.Completed != 1 || s.Failed != 1 || s.Cancelled != 1 {
		t.Errorf("summary after the restart = %+v", s)
	}
}

func TestADamagedLineLosesOnlyItself(t *testing.T) {
	path := t.TempDir()
	before := startOnDisk(t, path, diskRoom, successHandler)
	id := submitShared(t, before, 2).ID
	awaitStoredEnd(t, before, id)
	file := filepath.Join(path, id+diskBatchSuffix)
	whole, err := os.ReadFile(file)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(file, append(append([]byte{}, "\x00\x00\x00\n"...), whole...), 0o600); err != nil {
		t.Fatal(err)
	}
	b := readShared(t, startOnDisk(t, path, diskRoom, neverRun(t)), id)
	if got := itemStatuses(b); b.Status != "completed" || !reflect.DeepEqual(got, []string{"success", "success"}) {
		t.Errorf("after the damage: %s, items %v", b.Status, got)
	}
}

func TestARetryUnderAKeyAfterARestartRunsNothing(t *testing.T) {
	path := t.TempDir()
	before := startOnDisk(t, path, diskRoom, successHandler)
	submit := func(p *Processor, items int) (*Batch, error) {
		return p.SubmitWithKeyAs(context.Background(), sharedCaller, "key-1", "", makeRequests(items), 1)
	}
	b, err := submit(before, 2)
	if err != nil {
		t.Fatal(err)
	}
	awaitStoredEnd(t, before, b.ID)
	// The copy in memory goes before the batch expires.
	before.evictExpiredLocal(b.GetCompletedAt().Add(maxLocalCopyAge + time.Second))
	if _, inMemory := before.Get(b.ID); inMemory {
		t.Fatal("the batch is still in memory")
	}

	copied := t.TempDir()
	if err := os.CopyFS(copied, os.DirFS(path)); err != nil {
		t.Fatal(err)
	}
	for where, p := range map[string]*Processor{"the same gateway": before, "after a restart": startOnDisk(t, copied, diskRoom, neverRun(t))} {
		again, err := submit(p, 2)
		if err != nil || again.ID != b.ID || again.GetStatus() != "completed" {
			t.Errorf("%s: a retry = %+v, %v", where, again, err)
		}
		if _, err := submit(p, 3); !errors.Is(err, ErrIdempotencyKeyReused) {
			t.Errorf("%s: another request under the key: %v, want ErrIdempotencyKeyReused", where, err)
		}
		p.evictExpiredLocal(b.ExpiresAt.Add(time.Second))
		if _, err := submit(p, 2); !errors.Is(err, ErrIdempotencyKeyExpired) {
			t.Errorf("%s: a retry after the batch expired: %v, want ErrIdempotencyKeyExpired", where, err)
		}
	}
}

func TestExpiredBatchesLeaveTheDisk(t *testing.T) {
	path := t.TempDir()
	p := startOnDisk(t, path, diskRoom, successHandler)
	id := submitShared(t, p, 1).ID
	awaitStoredEnd(t, p, id)
	expires := *onDiskRecord(t, path, id).ExpiresAt

	p.evictExpiredLocal(expires.Add(-time.Second))
	readShared(t, p, id)
	p.evictExpiredLocal(expires.Add(time.Second))
	if _, err := p.GetFor(id, sharedOrg); !errors.Is(err, ErrNotFound) {
		t.Errorf("an expired batch: %v, want ErrNotFound", err)
	}
	if left, err := os.ReadDir(path); err != nil || len(left) != 0 || p.disk.used != 0 {
		t.Errorf("left on the disk: %v, %d bytes counted, %v", left, p.disk.used, err)
	}
}

// A folder that is full does not stop batches: they are in memory only, for an
// hour, as on a gateway that has no folder.
func TestABatchThatDoesNotFitIsInMemoryOnly(t *testing.T) {
	for name, tc := range map[string]struct{ maxBytes, items int64 }{
		"no room for the batch":       {maxBytes: 0, items: 1},
		"no room for all its results": {maxBytes: 2 * diskBlock, items: 100},
	} {
		t.Run(name, func(t *testing.T) {
			path := t.TempDir()
			p := startOnDisk(t, path, tc.maxBytes, successHandler)
			b := submitShared(t, p, int(tc.items))
			waitFor(t, "the batch to finish", func() bool { return readShared(t, p, b.ID).Status == "completed" })
			got := readShared(t, p, b.ID)
			waitFor(t, "the shorter time", func() bool {
				got = readShared(t, p, b.ID)
				return got.ExpiresAt.Sub(*got.CompletedAt) == maxLocalCopyAge
			})
			if s := got.Summary(); s.Completed != int(tc.items) {
				t.Errorf("summary = %+v", s)
			}
			if rows, err := p.ListFor(sharedOrg); err != nil || len(rows) != 1 || rows[0].Status != "completed" {
				t.Errorf("the listing = %+v, %v", rows, err)
			}
			// A restart must not find a part of it: the client has read it whole.
			if left, _ := os.ReadDir(path); len(left) != 0 || p.disk.used != 0 || len(p.disk.orgUsed) != 0 {
				t.Errorf("left on the disk: %v, %d bytes counted", left, p.disk.used)
			}
			p.evictExpiredLocal(got.ExpiresAt.Add(time.Second))
			if _, err := p.GetFor(b.ID, sharedOrg); !errors.Is(err, ErrNotFound) {
				t.Errorf("after an hour: %v, want ErrNotFound", err)
			}
		})
	}
}

// leavingBatch is a batch that has ended, and whose end the disk does not take.
func leavingBatch() *Batch {
	now := time.Now()
	return &Batch{ID: "batch-0123456789ab", OrgID: sharedOrg, Status: "completed", CompletedAt: &now, storedStatus: "processing"}
}

// loadHook calls before, then reads the disk.
type loadHook struct {
	*DiskStore
	before func()
}

func (s loadHook) Load(ctx context.Context, id string) (StoredBatch, bool, error) {
	s.before()
	return s.DiskStore.Load(ctx, id)
}

// A read that did not find the batch settled in memory looks on the disk, which
// it has left meanwhile.
func TestAReadFindsABatchThatLeavesTheDisk(t *testing.T) {
	p := startOnDisk(t, t.TempDir(), diskRoom, successHandler)
	b := leavingBatch()
	p.batches.Store(b.ID, b)
	p.shared = loadHook{p.disk, func() { p.keepInMemory(b, errors.New("no room")) }}
	if got, err := p.GetFor(b.ID, sharedOrg); err != nil || got.Status != "completed" {
		t.Fatalf("get = %+v, %v", got, err)
	}
	if _, err := p.GetFor(b.ID, "another-org"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("another organization: %v, want ErrNotFound", err)
	}
}

// A listing reads the disk first, then memory. It waits for a batch that is
// between the two, and does not leave it out.
func TestAListingWaitsForABatchThatLeavesTheDisk(t *testing.T) {
	p := startOnDisk(t, t.TempDir(), diskRoom, successHandler)
	b := leavingBatch()
	p.disk.mu.Lock() // the removal from the disk takes long
	left := make(chan struct{})
	go func() {
		defer close(left)
		p.keepInMemory(b, errors.New("no room"))
	}()
	waitFor(t, "the batch to be held", func() bool {
		if !b.mu.TryLock() {
			return true
		}
		b.mu.Unlock()
		return false
	})
	p.disk.mu.Unlock()
	if _, ok := b.settledRow(func(string) bool { return true }); !ok {
		t.Error("the listing leaves the batch out")
	}
	<-left
}

func TestOneOrganizationLeavesOthersRoom(t *testing.T) {
	p := startOnDisk(t, t.TempDir(), 4*diskBlock, successHandler)
	stored := func(org string) int {
		b, err := p.SubmitFor(makeRequests(1), 1, "", Caller{OrgID: org, KeyID: "key-" + org})
		if err != nil {
			t.Fatal(err)
		}
		waitFor(t, "the batch to finish", func() bool {
			got, err := p.GetFor(b.ID, org)
			return err == nil && got.ExpiresAt != nil
		})
		return len(p.disk.list(func(b *diskBatch) bool { return b.orgID == org }))
	}
	for i, want := range []int{1, 2, 2} {
		if got := stored("busy"); got != want {
			t.Fatalf("after batch %d of one organization the disk has %d of them, want %d", i+1, got, want)
		}
	}
	if got := stored("other"); got != 1 {
		t.Errorf("another organization has %d batches on the disk, want 1", got)
	}
}

// startsAs is what the config file gives a key that is first in it: the value
// tells one from the next.
func startsAs(org, value string) auth.Identity {
	return auth.Identity{KeyID: "cfg_1", OrgID: org, KeyPrint: value}
}

// callerAs is key without its credentials: no item is refused.
func callerAs(key auth.Identity) Caller {
	return Caller{KeyID: key.KeyID, OrgID: key.OrgID, keyPrint: key.KeyPrint}
}

func submitAs(t *testing.T, p *Processor, key auth.Identity, idempotencyKey string) *Batch {
	t.Helper()
	caller := callerAs(key)
	submit := func() (*Batch, error) { return p.SubmitFor(makeRequests(1), 1, "", caller) }
	if idempotencyKey != "" {
		submit = func() (*Batch, error) {
			return p.SubmitWithKeyAs(context.Background(), caller, p.KeyName(key)+idempotencyKey, "", makeRequests(1), 1)
		}
	}
	b, err := submit()
	if err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the batch to finish", func() bool {
		got, err := p.GetForKey(b.ID, key)
		return err == nil && got.GetCompletedAt() != nil
	})
	return b
}

func wantOwnedBy(t *testing.T, p *Processor, ids []string, owner, other auth.Identity) {
	t.Helper()
	for _, id := range ids {
		if _, err := p.GetForKey(id, owner); err != nil {
			t.Errorf("its key reads %s: %v", id, err)
		}
		if _, err := p.GetForKey(id, other); !errors.Is(err, ErrNotFound) {
			t.Errorf("another key reads %s: %v, want ErrNotFound", id, err)
		}
		if _, err := p.CancelForKey(id, other); !errors.Is(err, ErrNotFound) {
			t.Errorf("another key cancels %s: %v, want ErrNotFound", id, err)
		}
	}
	if rows, err := p.ListForKey(owner); err != nil || len(rows) != len(ids) {
		t.Errorf("its key lists %+v, %v, want %d batches", rows, err, len(ids))
	}
	if rows, err := p.ListForKey(other); err != nil || len(rows) != 0 {
		t.Errorf("another key lists %+v, %v", rows, err)
	}
}

func TestAStoredBatchStaysWithItsKeyWhenTheKeyListChanges(t *testing.T) {
	for _, org := range []string{"", sharedOrg} {
		t.Run("org="+org, func(t *testing.T) {
			path := t.TempDir()
			first, next := startsAs(org, "first"), startsAs(org, "next")
			before := startOnDisk(t, path, diskRoom, successHandler)
			ids := []string{submitAs(t, before, first, "").ID, submitAs(t, before, first, "retry-1").ID}
			for _, id := range ids {
				awaitStoredEnd(t, before, id)
			}

			after := startOnDisk(t, path, diskRoom, successHandler)
			moved := first
			moved.KeyID = "cfg_2"
			wantOwnedBy(t, after, ids, moved, next)
			if again := submitAs(t, after, moved, "retry-1"); again.ID != ids[1] {
				t.Errorf("a retry of the moved key made another batch: %s, want %s", again.ID, ids[1])
			}
			if fresh := submitAs(t, after, next, "retry-1"); fresh.ID == ids[1] {
				t.Error("another key got the batch of the first under the same idempotency key")
			}
		})
	}
}

func TestAReplicatedBatchIsNotReadByAKeyInItsKeysPlace(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		for _, org := range []string{"", sharedOrg} {
			p := NewSharedProcessor(successHandler, store)
			t.Cleanup(p.Stop)
			first, next := startsAs(org, "first"), startsAs(org, "next")
			ids := []string{submitAs(t, p, first, "").ID, submitAs(t, p, first, "retry-1").ID}
			wantOwnedBy(t, p, ids, first, next)
			_, err := p.SubmitWithKeyAs(context.Background(), callerAs(next), p.KeyName(next)+"retry-1", "", makeRequests(1), 1)
			if !errors.Is(err, ErrIdempotencyKeyReused) {
				t.Errorf("another key's retry: %v, want ErrIdempotencyKeyReused", err)
			}
			if _, err := p.ResumeAs(context.Background(), CallerForAPIKey(r7Submit(""), next), ids[1], ""); !errors.Is(err, ErrNotFound) {
				t.Errorf("another key resumes the batch: %v, want ErrNotFound", err)
			}
		}
	})
}

// A retry is answered from the record, and waits for no other key's submit.
func TestARetryWaitsOnlyForItsOwnKey(t *testing.T) {
	p := startOnDisk(t, t.TempDir(), diskRoom, successHandler)
	key := startsAs(sharedOrg, "first")
	id := submitAs(t, p, key, "retry-1").ID
	awaitStoredEnd(t, p, id)
	p.batches.Delete(id)
	defer p.lockKeyed("batch-of-another-key")()
	if err := os.Remove(p.disk.file(id)); err != nil {
		t.Fatal(err) // so that a retry that reads the results fails
	}
	b, err := p.SubmitWithKeyAs(context.Background(), callerAs(key), p.KeyName(key)+"retry-1", "", makeRequests(1), 1)
	if err != nil || b.ID != id || b.GetStatus() != "completed" {
		t.Errorf("a retry = %+v, %v, want the batch %s", b, err, id)
	}
}

func TestOneSubmitAtATimeUnderAnIdempotencyKey(t *testing.T) {
	var ran atomic.Int32
	p := startOnDisk(t, t.TempDir(), diskRoom, func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		ran.Add(1)
		return successHandler(ctx, req)
	})
	var submits sync.WaitGroup
	for range 50 {
		submits.Go(func() { submitAs(t, p, startsAs(sharedOrg, "first"), "retry-1") })
	}
	submits.Wait()
	if ran.Load() != 1 {
		t.Errorf("the item ran %d times", ran.Load())
	}
}
