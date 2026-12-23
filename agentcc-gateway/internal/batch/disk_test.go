package batch

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	diskRetention = 24 * time.Hour
	diskRoom      = 1 << 20
)

// startOnDisk is a gateway that keeps its batches in the folder path. A second
// one started on the same folder finds it as a kill of the first left it.
func startOnDisk(t *testing.T, path string, maxBytes int64, run BatchHandler) *Processor {
	t.Helper()
	store, err := OpenDiskStore(path, maxBytes, diskRetention)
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

func awaitStoredEnd(t *testing.T, path, id string) {
	t.Helper()
	waitFor(t, "the end of the batch on the disk", func() bool { return onDiskRecord(t, path, id).CompletedAt != nil })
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
	awaitStoredEnd(t, path, id)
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
	awaitStoredEnd(t, path, id)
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
	awaitStoredEnd(t, path, b.ID)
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
	awaitStoredEnd(t, path, id)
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
	const block = 4 << 10
	for name, tc := range map[string]struct{ maxBytes, items int64 }{
		"no room for the batch":       {maxBytes: 0, items: 1},
		"no room for all its results": {maxBytes: block, items: 100},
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
			p.evictExpiredLocal(got.ExpiresAt.Add(time.Second))
			if _, err := p.GetFor(b.ID, sharedOrg); !errors.Is(err, ErrNotFound) {
				t.Errorf("after an hour: %v, want ErrNotFound", err)
			}
			if left, _ := os.ReadDir(path); len(left) != 0 || p.disk.used != 0 {
				t.Errorf("left on the disk: %v, %d bytes counted", left, p.disk.used)
			}
		})
	}
}
