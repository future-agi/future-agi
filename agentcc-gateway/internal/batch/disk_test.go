package batch

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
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
	if _, err := f.WriteString(`{"results":{"1":{"index":1,"error":"` + strings.Repeat("long ", 1000)); err != nil {
		t.Fatal(err)
	}
	f.Close()

	var first string
	for _, when := range []string{"the first restart", "the second restart"} {
		p := startOnDisk(t, path, diskRoom, neverRun(t))
		b := readShared(t, p, id)
		if info, err := os.Stat(p.disk.file(id)); err != nil || info.Size() != p.disk.batches[id].size {
			t.Errorf("%s: the file has %+v, %v, want the %d bytes of its whole lines", when, info, err, p.disk.batches[id].size)
		}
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
			if left, _ := os.ReadDir(path); len(left) != 0 || p.disk.used != 0 || len(p.disk.ownerUsed) != 0 {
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

// A read of a batch whose end is not stored yet waits for that, or until the
// batch has left the disk.
func TestAReadWaitsForABatchThatLeavesTheDisk(t *testing.T) {
	p := startOnDisk(t, t.TempDir(), diskRoom, successHandler)
	b := leavingBatch()
	p.batches.Store(b.ID, b)
	if _, err := p.GetFor(b.ID, "another-org"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("another organization: %v, want ErrNotFound", err)
	}
	read := make(chan string, 2)
	for range cap(read) {
		go func() {
			got, err := p.GetFor(b.ID, sharedOrg)
			if err != nil {
				read <- err.Error()
				return
			}
			read <- got.Status
		}()
	}
	select {
	case got := <-read:
		t.Fatalf("a read before the batch has left answers %s", got)
	case <-time.After(20 * time.Millisecond):
	}
	p.keepInMemory(b, errors.New("no room"))
	for range cap(read) {
		if got := <-read; got != "completed" {
			t.Errorf("a read = %s, want completed", got)
		}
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

func TestOneOwnerLeavesOthersRoom(t *testing.T) {
	for name, callers := range map[string][2]Caller{
		"organizations":               {{OrgID: "busy", KeyID: "key-1"}, {OrgID: "other", KeyID: "key-2"}},
		"keys without one":            {{KeyID: "key-1"}, {KeyID: "key-2"}},
		"such keys of the configfile": {{KeyID: "cfg_1", keyPrint: "first"}, {KeyID: "cfg_1", keyPrint: "next"}},
	} {
		t.Run(name, func(t *testing.T) {
			p := startOnDisk(t, t.TempDir(), 4*diskBlock, successHandler)
			had := 0
			stored := func(caller Caller) bool {
				b, err := p.SubmitFor(makeRequests(1), 1, "", caller)
				if err != nil {
					t.Fatal(err)
				}
				waitFor(t, "the batch to finish", func() bool {
					got, err := p.GetFor(b.ID, caller.OrgID)
					return err == nil && got.CompletedAt != nil
				})
				has := len(p.disk.list(func(*diskBatch) bool { return true }))
				defer func() { had = has }()
				return has == had+1
			}
			for i, want := range []bool{true, true, false} {
				if got := stored(callers[0]); got != want {
					t.Fatalf("batch %d of the first is on the disk: %t, want %t", i+1, got, want)
				}
			}
			if !stored(callers[1]) {
				t.Error("the batch of the other is not on the disk")
			}
		})
	}
}

// startsAs is what the config file gives a key that is first in it: the value
// tells one from the next.
func startsAs(org, value string) auth.Identity {
	return auth.Identity{KeyID: "cfg_1", OrgID: org, KeyPrint: value}
}

// callerAs is key without its credentials: no item is refused.
func callerAs(key auth.Identity) Caller {
	return Caller{KeyID: key.KeyID, OrgID: key.OrgID, keyPrint: key.KeyPrint, kind: callerKindAPIKey, principal: context.Background()}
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
		got, err := p.GetForKey(context.Background(), b.ID, key)
		return err == nil && got.GetCompletedAt() != nil
	})
	return b
}

func wantOwnedBy(t *testing.T, p *Processor, ids []string, owner, other auth.Identity) {
	t.Helper()
	for _, id := range ids {
		if _, err := p.GetForKey(context.Background(), id, owner); err != nil {
			t.Errorf("its key reads %s: %v", id, err)
		}
		if _, err := p.GetForKey(context.Background(), id, other); !errors.Is(err, ErrNotFound) {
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

func TestAReplicatedBatchBelongsToTheValueOfItsKey(t *testing.T) {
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
			if _, err := p.ResumeAs(context.Background(), callerAs(first), ids[1], ""); err != nil {
				t.Errorf("its key resumes the batch: %v", err)
			}
			if _, err := p.ResumeAs(context.Background(), callerAs(next), ids[1], ""); !errors.Is(err, ErrNotFound) {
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
	p.shared = slowCreate{p.disk, func() error { time.Sleep(10 * time.Millisecond); return nil }}
	var submits sync.WaitGroup
	for range 50 {
		submits.Go(func() { submitAs(t, p, startsAs(sharedOrg, "first"), "retry-1") })
	}
	submits.Wait()
	if ran.Load() != 1 {
		t.Errorf("the item ran %d times", ran.Load())
	}
}

// A submit under the key finds the batch in memory and must still find it there. Without
// such a submit the stored batch leaves memory.
func TestAnEndedBatchLeavesMemoryBesideNoSubmitUnderItsKey(t *testing.T) {
	last := make(chan struct{})
	p := startOnDisk(t, t.TempDir(), diskRoom, func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		<-last
		return successHandler(ctx, req)
	})
	b, err := p.SubmitWithKeyAs(t.Context(), sharedCaller, "retry-1", "", makeRequests(1), 1)
	if err != nil {
		t.Fatal(err)
	}
	id := b.ID
	unlock := p.lockKeyed(id)
	close(last)
	awaitStoredEnd(t, p, id)
	time.Sleep(100 * time.Millisecond)
	if _, held := p.Get(id); !held {
		t.Error("the batch left memory during a submit under its key")
	}
	unlock()
	for deadline := time.Now().Add(sharedWait); ; time.Sleep(time.Millisecond) {
		if _, held := p.Get(id); !held {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the stored batch is still in memory")
		}
	}
}

func TestRetriesUnderAKeyWhileItsBatchEndsRunNothing(t *testing.T) {
	ran := make(map[string]int)
	var mu sync.Mutex
	p := startOnDisk(t, t.TempDir(), 1<<30, func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		mu.Lock()
		ran[req.Model]++
		mu.Unlock()
		return successHandler(ctx, req)
	})
	for i := range 300 {
		key := fmt.Sprintf("key-%d", i)
		submit := func() (*Batch, error) {
			return p.SubmitWithKeyAs(context.Background(), sharedCaller, key, "", []*models.ChatCompletionRequest{{Model: key}}, 1)
		}
		b, err := submit()
		if err != nil {
			t.Fatal(err)
		}
		var ended atomic.Bool
		var retries sync.WaitGroup
		for range 2 {
			retries.Go(func() {
				for !ended.Load() {
					_, _ = submit()
				}
			})
		}
		awaitStoredEnd(t, p, b.ID)
		time.Sleep(300 * time.Microsecond)
		ended.Store(true)
		retries.Wait()
	}
	mu.Lock()
	defer mu.Unlock()
	for key, n := range ran {
		if n != 1 {
			t.Errorf("the item under %s ran %d times", key, n)
		}
	}
}

// slowCreate stores a new batch after before, if that has no error.
type slowCreate struct {
	*DiskStore
	before func() error
}

func (s slowCreate) Create(ctx context.Context, id, orgID, owner string, record []byte, lease, ttl time.Duration) error {
	if err := s.before(); err != nil {
		return err
	}
	return s.DiskStore.Create(ctx, id, orgID, owner, record, lease, ttl)
}

// A client whose submit has no answer yet can list the batch and stop it.
func TestACancelStopsABatchThatIsBeingStored(t *testing.T) {
	key := startsAs(sharedOrg, "first")
	for name, tc := range map[string]struct {
		idempotencyKey string
		stored         error
	}{
		"a submit":                     {},
		"a submit under a key":         {idempotencyKey: "retry-1"},
		"a submit that finds no room":  {stored: statedir.ErrFull},
		"one under a key, and no room": {idempotencyKey: "retry-1", stored: statedir.ErrFull},
	} {
		t.Run(name, func(t *testing.T) {
			path := t.TempDir()
			p := startOnDisk(t, path, diskRoom, neverRun(t))
			storing, store := make(chan struct{}), make(chan struct{})
			p.shared = slowCreate{p.disk, func() error { close(storing); <-store; return tc.stored }}
			submitted := make(chan error, 1)
			go func() {
				var err error
				if tc.idempotencyKey == "" {
					_, err = p.SubmitFor(makeRequests(3), 1, "", callerAs(key))
				} else {
					_, err = p.SubmitWithKeyAs(context.Background(), callerAs(key), tc.idempotencyKey, "", makeRequests(3), 1)
				}
				submitted <- err
			}()
			<-storing
			rows, err := p.ListForKey(key)
			if err != nil || len(rows) != 1 || rows[0].Status != "processing" {
				t.Fatalf("the listing while the batch is stored = %+v, %v", rows, err)
			}
			id := rows[0].ID

			// The key, the key again, and the console.
			answers := make(chan string, 3)
			answer := func(b *Batch, err error) {
				if err != nil {
					answers <- err.Error()
					return
				}
				answers <- b.GetStatus()
			}
			go func() { answer(p.CancelForKey(id, key)) }()
			go func() { answer(p.CancelForKey(id, key)) }()
			go func() { answer(p.CancelFor(id, sharedOrg)) }()
			b, _ := p.Get(id)
			waitFor(t, "the cancel", func() bool { return b.GetStatus() == "cancelled" })
			close(store)
			for range cap(answers) {
				if got := <-answers; got != "cancelled" {
					t.Errorf("a cancel answers %s, want cancelled", got)
				}
			}
			if err := <-submitted; err != nil {
				t.Errorf("the submit: %v", err)
			}
			waitFor(t, "the end of the batch", func() bool { return b.GetCompletedAt() != nil })
			if got := itemStatuses(readShared(t, p, id)); !reflect.DeepEqual(got, []string{"cancelled", "cancelled", "cancelled"}) {
				t.Errorf("items %v", got)
			}
			if tc.stored == nil {
				awaitStoredEnd(t, p, id)
				if got := readShared(t, startOnDisk(t, path, diskRoom, neverRun(t)), id); got.Status != "cancelled" {
					t.Errorf("after a restart: %s", got.Status)
				}
			}
		})
	}
}

// Each of many batches is stopped as soon as a listing has it, on a disk that is
// slow, with and without room for them.
func TestEveryCancelOfAListedBatchStopsIt(t *testing.T) {
	const batches = 200
	for name, room := range map[string]int64{"room for all": 4 * batches * diskBlock, "room for some": batches / 2 * diskBlock} {
		t.Run(name, func(t *testing.T) {
			p := startOnDisk(t, t.TempDir(), room, func(ctx context.Context, _ *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
				<-ctx.Done()
				return nil, nil, ctx.Err()
			})
			p.shared = slowCreate{p.disk, func() error { time.Sleep(5 * time.Millisecond); return nil }}
			var work sync.WaitGroup
			work.Go(func() {
				for range batches {
					work.Go(func() { submitShared(t, p, 2) })
					time.Sleep(200 * time.Microsecond)
				}
			})
			seen := make(map[string]bool)
			waitFor(t, "all batches in the listing", func() bool {
				rows, err := p.ListFor(sharedOrg)
				if err != nil {
					t.Error(err)
				}
				for _, row := range rows {
					if seen[row.ID] {
						continue
					}
					seen[row.ID] = true
					work.Go(func() {
						if b, err := p.CancelFor(row.ID, sharedOrg); err != nil || b.GetStatus() != "cancelled" {
							t.Errorf("a cancel = %+v, %v", b, err)
						}
					})
				}
				return len(seen) == batches
			})
			work.Wait()
			for id := range seen {
				waitFor(t, "the end of the batch", func() bool { return readShared(t, p, id).CompletedAt != nil })
			}
		})
	}
}

// keepFile makes the file of a batch one that can be neither written nor
// deleted, until release.
func keepFile(t *testing.T, p *Processor, id string) (release func()) {
	t.Helper()
	file := p.disk.file(id)
	inside := filepath.Join(file, "inside")
	if err := errors.Join(os.Remove(file), os.Mkdir(file, 0o700), os.WriteFile(inside, nil, 0o600)); err != nil {
		t.Fatal(err)
	}
	return func() {
		if err := os.Remove(inside); err != nil {
			t.Fatal(err)
		}
	}
}

func TestABatchIsGoneAlsoWhenItsFileStays(t *testing.T) {
	for name, running := range map[string]bool{"it expires": false, "its end cannot be stored": true} {
		t.Run(name, func(t *testing.T) {
			path := t.TempDir()
			gate := newItemGate()
			p := startOnDisk(t, path, diskRoom, gate.run)
			b := submitShared(t, p, 1)
			gate.awaitArrival(t, "the item")
			var release func()
			if running {
				release = keepFile(t, p, b.ID)
			}
			gate.letOneThrough(t)
			waitFor(t, "the end of the batch", func() bool { return readShared(t, p, b.ID).CompletedAt != nil })
			if !running {
				awaitStoredEnd(t, p, b.ID)
				release = keepFile(t, p, b.ID)
			}
			expires := *readShared(t, p, b.ID).ExpiresAt
			p.evictExpiredLocal(expires.Add(time.Second))
			if got, err := p.GetFor(b.ID, sharedOrg); !errors.Is(err, ErrNotFound) {
				t.Errorf("after its time: %+v, %v, want ErrNotFound", got, err)
			}
			if rows, err := p.ListFor(sharedOrg); err != nil || len(rows) != 0 {
				t.Errorf("the listing after its time = %+v, %v", rows, err)
			}
			if p.disk.used == 0 {
				t.Error("the file that stays is not counted")
			}
			release()
			p.evictExpiredLocal(expires.Add(2 * time.Second))
			if left, err := os.ReadDir(path); err != nil || len(left) != 0 || p.disk.used != 0 {
				t.Errorf("left on the disk: %v, %d bytes counted, %v", left, p.disk.used, err)
			}
		})
	}
}

// A retry under the key of a batch whose file cannot be read runs it again, and
// the new file does not go at the old one's time.
func TestABatchTakesThePlaceOfAFileThatCannotBeRead(t *testing.T) {
	path := t.TempDir()
	id := keyedBatchID(sharedOrg, "retry-1")
	if err := os.WriteFile(filepath.Join(path, id+diskBatchSuffix), []byte(`{"record":{"batch_id":7}}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	p := startOnDisk(t, path, diskRoom, successHandler)
	b, err := p.SubmitWithKeyAs(context.Background(), sharedCaller, "retry-1", "", makeRequests(1), 1)
	if err != nil || b.ID != id {
		t.Fatalf("a retry = %+v, %v, want the batch %s", b, err, id)
	}
	awaitStoredEnd(t, p, id)
	p.disk.Sweep(time.Now().Add(2 * diskRetention))
	if rec := onDiskRecord(t, path, id); rec.Status != "completed" || p.disk.used != diskBlock {
		t.Errorf("the file says %s, and %d bytes are counted", rec.Status, p.disk.used)
	}
}

func TestAFileThatCannotBeReadGoesAtItsTime(t *testing.T) {
	path := t.TempDir()
	const id = "batch-0123456789ab"
	file := filepath.Join(path, id+diskBatchSuffix)
	if err := os.WriteFile(file, []byte(`{"record":{"batch_id":7}}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	written := time.Now().Add(-time.Hour)
	if err := os.Chtimes(file, written, written); err != nil {
		t.Fatal(err)
	}
	p := startOnDisk(t, path, diskRoom, successHandler)
	if _, err := p.GetFor(id, sharedOrg); !errors.Is(err, ErrNotFound) {
		t.Errorf("get: %v, want ErrNotFound", err)
	}
	p.evictExpiredLocal(written.Add(diskRetention - time.Minute))
	if _, err := os.Stat(file); err != nil || p.disk.used != diskBlock {
		t.Errorf("before its time: %v, %d bytes counted", err, p.disk.used)
	}
	p.evictExpiredLocal(written.Add(diskRetention + time.Minute))
	if _, err := os.Stat(file); !errors.Is(err, os.ErrNotExist) || p.disk.used != 0 {
		t.Errorf("after its time: %v, %d bytes counted", err, p.disk.used)
	}
}

// The disk does not take the cancel, and the item that runs does not end yet.
func TestACancelThatCannotBeStoredCounts(t *testing.T) {
	path := t.TempDir()
	started, end := make(chan struct{}), make(chan struct{})
	p := startOnDisk(t, path, diskRoom, func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		close(started)
		<-end
		return successHandler(ctx, req)
	})
	b := submitShared(t, p, 2)
	<-started
	keepFile(t, p, b.ID)()
	if got, err := p.CancelFor(b.ID, sharedOrg); err != nil || got.Status != "cancelled" || got.CompletedAt != nil {
		t.Errorf("the cancel = %+v, %v", got, err)
	}
	close(end)
	waitFor(t, "the end of the batch", func() bool { return readShared(t, p, b.ID).CompletedAt != nil })
	got := readShared(t, p, b.ID)
	if items := itemStatuses(got); got.Status != "cancelled" || !reflect.DeepEqual(items, []string{"cancelled", "success"}) || got.ExpiresAt.Sub(*got.CompletedAt) != maxLocalCopyAge {
		t.Errorf("after its end: %s, items %v, until %v", got.Status, items, got.ExpiresAt)
	}
}
