package batch

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"
)

var otherCaller = Caller{OrgID: "org-other", KeyID: "key-other"}

// startToRemove is a gateway that keeps its batches in memory, or in the folder
// path.
func startToRemove(t *testing.T, path string, run BatchHandler) *Processor {
	t.Helper()
	if path != "" {
		return startOnDisk(t, path, 4*diskRoom, run)
	}
	p := NewProcessor(run)
	t.Cleanup(p.Stop)
	return p
}

func TestRemoveOrgLeavesNoBatchOfIt(t *testing.T) {
	for name, path := range map[string]string{"in memory": "", "on the disk": t.TempDir()} {
		t.Run(name, func(t *testing.T) {
			gate := newItemGate()
			p := startToRemove(t, path, gate.run)
			submit := func(caller Caller, key string) (*Batch, error) {
				if key == "" {
					return p.SubmitFor(makeRequests(1), 1, "", caller)
				}
				return p.SubmitWithKeyAs(context.Background(), caller, key, "", makeRequests(1), 1)
			}
			start := func(caller Caller, key string) *Batch {
				b, err := submit(caller, key)
				if err != nil {
					t.Fatal(err)
				}
				gate.awaitArrival(t, "the item")
				return b
			}
			ended := []*Batch{start(sharedCaller, "")}
			gate.letOneThrough(t)
			ended = append(ended, start(sharedCaller, "retry-1"))
			gate.letOneThrough(t)
			theirs := start(otherCaller, "retry-1")
			gate.letOneThrough(t)
			for _, b := range append(ended, theirs) {
				waitFor(t, "the end of the batch", func() bool { return b.GetCompletedAt() != nil })
				if path != "" {
					awaitStoredEnd(t, p, b.ID)
				}
			}
			p.batches.Delete(ended[0].ID) // with a folder, memory keeps a batch for an hour
			want := 2
			if path != "" {
				want = 3
			}
			running := start(sharedCaller, "retry-2")

			p.RefuseOrg(sharedOrg, true)
			if removed, damaged, err := p.RemoveOrg(sharedOrg); removed != want || damaged != 0 || err != nil {
				t.Errorf("removed %d, %d damaged, %v, want %d", removed, damaged, err, want)
			}
			waitFor(t, "the end of what ran", func() bool { return running.GetCompletedAt() != nil })
			for _, key := range []string{"", "retry-3"} {
				if _, err := submit(sharedCaller, key); !errors.Is(err, ErrStateUnavailable) {
					t.Errorf("a new batch under %q: %v, want ErrStateUnavailable", key, err)
				}
			}
			check := func(p *Processor, when string) {
				t.Helper()
				for _, b := range append(ended, running) {
					if _, err := p.GetFor(b.ID, sharedOrg); !errors.Is(err, ErrNotFound) {
						t.Errorf("%s: %v, want ErrNotFound", when, err)
					}
				}
				if rows, err := p.ListFor(sharedOrg); err != nil || len(rows) != 0 {
					t.Errorf("%s: the listing = %+v, %v", when, rows, err)
				}
				if b, err := p.GetFor(theirs.ID, otherCaller.OrgID); err != nil || b.GetStatus() != "completed" {
					t.Errorf("%s: the batch of another organization = %+v, %v", when, b, err)
				}
			}
			check(p, "after the removal")
			if path != "" {
				if left, err := os.ReadDir(path); err != nil || len(left) != 1 || p.disk.used != diskBlock {
					t.Errorf("left on the disk: %v, %d bytes counted, %v", left, p.disk.used, err)
				}
				check(startToRemove(t, path, neverRun(t)), "after a restart")
			}

			p.RefuseOrg(sharedOrg, false)
			if again := start(sharedCaller, "retry-1"); again.ID != ended[1].ID {
				t.Errorf("the batch after the resume is %s, want %s", again.ID, ended[1].ID)
			}
			gate.letOneThrough(t)
		})
	}
}

// A submit that is under way when the organization is removed leaves nothing.
func TestNoSubmitOutlivesTheRemovalOfItsOrg(t *testing.T) {
	for name, path := range map[string]string{"in memory": "", "on the disk": t.TempDir()} {
		t.Run(name, func(t *testing.T) {
			p := startToRemove(t, path, successHandler)
			if path != "" {
				p.shared = slowCreate{p.disk, func() error { time.Sleep(time.Millisecond); return nil }}
			}
			var submits sync.WaitGroup
			for i := range 200 {
				submits.Go(func() {
					time.Sleep(time.Duration(i) * 50 * time.Microsecond)
					var err error
					if i%2 == 0 {
						_, err = p.SubmitFor(makeRequests(1), 1, "", sharedCaller)
					} else {
						_, err = p.SubmitWithKeyAs(context.Background(), sharedCaller, "retry-"+string(rune('a'+i%7)), "", makeRequests(1), 1)
					}
					if err != nil && !errors.Is(err, ErrStateUnavailable) {
						t.Error(err)
					}
				})
			}
			time.Sleep(5 * time.Millisecond)
			p.RefuseOrg(sharedOrg, true)
			if _, _, err := p.RemoveOrg(sharedOrg); err != nil {
				t.Error(err)
			}
			submits.Wait()
			if rows, err := p.ListFor(sharedOrg); err != nil || len(rows) != 0 {
				t.Errorf("%d batches are left, %v", len(rows), err)
			}
			if path != "" {
				if left, err := os.ReadDir(path); err != nil || len(left) != 0 || p.disk.used != 0 {
					t.Errorf("%d files are left, %d bytes counted, %v", len(left), p.disk.used, err)
				}
			}
		})
	}
}

func TestRemoveOrgLooksAtTheFilesWithoutABatch(t *testing.T) {
	path := t.TempDir()
	file := func(id, content string) string {
		t.Helper()
		name := filepath.Join(path, id+diskBatchSuffix)
		if err := os.WriteFile(name, []byte(content+"\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		return name
	}
	mine := file("batch-000000000001", `{"record":{"batch_id":7,"org_id":"`+sharedOrg+`"}}`)
	theirs := file("batch-000000000002", `{"record":{"batch_id":7,"org_id":"org-other"}}`)
	unknown := file("batch-000000000003", `{"record":{"batch_id":7}}`)
	p := startToRemove(t, path, successHandler)
	if _, damaged, err := p.RemoveOrg(sharedOrg); damaged != 1 || err != nil {
		t.Errorf("%d damaged, %v, want 1", damaged, err)
	}
	for name, want := range map[string]bool{mine: false, theirs: true, unknown: true} {
		if _, err := os.Stat(name); (err == nil) != want {
			t.Errorf("%s is there: %t, want %t", name, err == nil, want)
		}
	}

	// One that cannot be deleted: the removal says so, and works when repeated.
	if os.Geteuid() == 0 {
		t.Skip("root deletes files from a read-only folder")
	}
	b := submitShared(t, p, 1)
	awaitStoredEnd(t, p, b.ID)
	if err := os.Chmod(path, 0o500); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(path, 0o700)
	if _, _, err := p.RemoveOrg(sharedOrg); err == nil {
		t.Error("the removal does not say that a file is left")
	}
	if err := os.Chmod(path, 0o700); err != nil {
		t.Fatal(err)
	}
	if _, damaged, err := p.RemoveOrg(sharedOrg); damaged != 1 || err != nil || p.disk.used != 2*diskBlock {
		t.Errorf("the second removal: %d damaged, %v, %d bytes counted", damaged, err, p.disk.used)
	}
}
