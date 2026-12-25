package logspool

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
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// openSpool opens the spool in the folder path, as a gateway that starts does.
// Each call of restart ends that gateway without a word and starts the next.
func openSpool(t *testing.T, path string, maxBytes int64) (s *DirStore, restart func() *DirStore) {
	t.Helper()
	var root *statedir.Root
	restart = func() *DirStore {
		if root != nil {
			root.Close()
		}
		var err error
		if root, err = statedir.Open(path, maxBytes); err != nil {
			t.Fatal(err)
		}
		dir, err := root.Dir("logs", 100)
		if err != nil {
			t.Fatal(err)
		}
		refused, err := root.Dir("logs-refused", 100)
		if err != nil {
			t.Fatal(err)
		}
		return NewDirStore(dir, refused, "daily")
	}
	t.Cleanup(func() { root.Close() })
	return restart(), restart
}

func putBatch(t *testing.T, s Spool, b *Batch) (evictedBatches, evictedRecords int) {
	t.Helper()
	gone, err := s.Put(context.Background(), b)
	if err != nil {
		t.Fatal(err)
	}
	return gone.Batches, gone.Records
}

func requestIDs(t *testing.T, s Spool) []string {
	t.Helper()
	batches, err := s.Oldest(context.Background(), 1000)
	if err != nil {
		t.Fatal(err)
	}
	var ids []string
	for _, st := range batches {
		if st.Corrupt || !st.Batch.Verify(testKey) {
			t.Fatalf("batch %s does not verify", st.ID)
		}
		for _, raw := range st.Batch.Entries {
			var e struct {
				RequestID string `json:"request_id"`
			}
			_ = json.Unmarshal(raw, &e)
			ids = append(ids, e.RequestID)
		}
	}
	return ids
}

func lease(t *testing.T, s Spool) Lease {
	t.Helper()
	l, err := s.Acquire(context.Background())
	if err != nil || l == nil {
		t.Fatalf("Acquire = %v, %v", l, err)
	}
	return l
}

func TestFolderSpoolKeepsItsBatchesOverARestart(t *testing.T) {
	ctx := context.Background()
	s, restart := openSpool(t, t.TempDir(), 1<<20)
	first := batch(t, entry("org-a", "req-1", 1, time.Now()))
	second := batch(t, entry("org-a", "req-2", 2, time.Now()), entry("org-b", "req-3", 4, time.Now()))
	second.SpooledAt = first.SpooledAt.Add(time.Second)
	second.Seal(testKey)
	putBatch(t, s, first)
	putBatch(t, s, second)

	s = restart()
	if got := requestIDs(t, s); !reflect.DeepEqual(got, []string{"req-1", "req-2", "req-3"}) {
		t.Fatalf("after a restart the spool holds %v", got)
	}
	st, err := s.Stats(ctx)
	if err != nil || st.Pending != 2 || st.Bytes == 0 || !st.Oldest.Equal(first.SpooledAt) {
		t.Fatalf("Stats = %+v, %v", st, err)
	}
	if x := spendOf(t, s, "daily"); total(x, "org-a") != 3 || total(x, "org-b") != 4 {
		t.Fatalf("spend = %v and %v, want 3 and 4", total(x, "org-a"), total(x, "org-b"))
	}

	second.Attempts = 5
	second.Seal(testKey)
	l := lease(t, s)
	if err := l.Update(ctx, second); err != nil {
		t.Fatal(err)
	}
	if err := l.Delivered(ctx, first.ID); err != nil {
		t.Fatal(err)
	}
	s = restart()
	left, err := s.Oldest(ctx, 10)
	if err != nil || len(left) != 1 || left[0].ID != second.ID || left[0].Batch.Attempts != 5 {
		t.Fatalf("after the first was delivered and the second tried 5 times: %+v, %v", left, err)
	}
	if x := spendOf(t, s, "daily"); total(x, "org-a") != 2 {
		t.Fatalf("spend of org-a = %v, want 2: a delivered batch is no longer the spool's", total(x, "org-a"))
	}
}

func TestFullFolderSpoolDropsTheOldestAndKeepsItsSpend(t *testing.T) {
	s, restart := openSpool(t, t.TempDir(), 12<<10) // three batches of one block each
	pad := strings.Repeat("x", 2000)
	add := func(id string, at time.Time) (int, int) {
		raw := entry("org-a", id, 1, time.Now())
		raw = append(raw[:len(raw)-1], []byte(`,"pad":"`+pad+`"}`)...)
		b := batch(t, raw)
		b.SpooledAt = at
		b.Seal(testKey)
		return putBatch(t, s, b)
	}
	now := time.Now()
	dropped := 0
	for i, id := range []string{"req-1", "req-2", "req-3", "req-4", "req-5"} {
		batches, records := add(id, now.Add(time.Duration(i)*time.Second))
		if batches != records {
			t.Fatalf("evicted %d batches with %d records, one record each", batches, records)
		}
		dropped += records
	}
	ids := requestIDs(t, s)
	if dropped == 0 || len(ids)+dropped != 5 || ids[len(ids)-1] != "req-5" || ids[0] == "req-1" {
		t.Fatalf("dropped %d and kept %v of 5, the oldest go first", dropped, ids)
	}
	if got := total(spendOf(t, s, "daily"), "org-a"); got != 5 {
		t.Fatalf("spend = %v, want 5: that of the dropped batches too", got)
	}
	s = restart()
	if got := total(spendOf(t, s, "daily"), "org-a"); got != 5 {
		t.Fatalf("spend after a restart = %v, want 5", got)
	}
	big := entry("org-a", "req-big", 1, now)
	big = append(big[:len(big)-1], []byte(`,"pad":"`+strings.Repeat("x", 20<<10)+`"}`)...)
	if _, err := s.Put(context.Background(), batch(t, big)); !errors.Is(err, ErrTooLarge) {
		t.Fatalf("a batch larger than the spool: %v, want ErrTooLarge", err)
	}
}

// Damaged while the gateway runs, a batch is dropped by the drain; damaged
// before the start, it is set aside.
func TestFolderSpoolDropsAnUnreadableBatchOnly(t *testing.T) {
	ctx := context.Background()
	path := t.TempDir()
	s, restart := openSpool(t, path, 1<<20)
	damaged := batch(t, entry("org-a", "req-1", 1, time.Now()))
	putBatch(t, s, damaged)
	putBatch(t, s, batch(t, entry("org-a", "req-2", 2, time.Now())))
	file := filepath.Join(path, "logs", statedir.Name(damaged.ID)+".rec")
	raw, err := os.ReadFile(file)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(file, raw[:len(raw)-20], 0o600); err != nil {
		t.Fatal(err)
	}
	batches, err := s.Oldest(ctx, 10)
	if err != nil || len(batches) != 2 {
		t.Fatalf("Oldest = %d batches, %v", len(batches), err)
	}
	for _, st := range batches {
		if st.Corrupt != (st.ID == damaged.ID) {
			t.Fatalf("batch %s: corrupt = %v", st.ID, st.Corrupt)
		}
	}
	if got := total(spendOf(t, s, "daily"), "org-a"); got != 2 {
		t.Fatalf("spend = %v, want 2", got)
	}
	s = restart()
	if got := requestIDs(t, s); !reflect.DeepEqual(got, []string{"req-2"}) {
		t.Fatalf("after a restart the spool holds %v", got)
	}
	if err := lease(t, s).Drop(ctx, damaged.ID); err != nil {
		t.Fatal(err)
	}
}

// A disk error for one batch, here a folder in its place, holds up no other.
func TestFolderSpoolPassesOverABatchTheDiskDoesNotGive(t *testing.T) {
	path := t.TempDir()
	s, _ := openSpool(t, path, 1<<20)
	first := batch(t, entry("org-a", "req-1", 1, time.Now()))
	putBatch(t, s, first)
	putBatch(t, s, batch(t, entry("org-a", "req-2", 2, time.Now())))
	file := filepath.Join(path, "logs", statedir.Name(first.ID)+".rec")
	if err := os.Remove(file); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(file, 0o700); err != nil {
		t.Fatal(err)
	}
	if got := requestIDs(t, s); !reflect.DeepEqual(got, []string{"req-2"}) {
		t.Fatalf("the spool gives %v, want the other batch", got)
	}
	if oldest, err := s.Oldest(context.Background(), 1); err != nil || len(oldest) != 1 {
		t.Fatalf("the oldest one it can give: %d, %v", len(oldest), err)
	}
	if got := total(spendOf(t, s, "daily"), "org-a"); got != 2 {
		t.Fatalf("spend = %v, want 2", got)
	}
}

// The order is that of writing, which is not that of the batches' times: the sends
// of one flush make theirs at the same time.
func TestFolderSpoolKeepsTheOrderOverARestart(t *testing.T) {
	s, restart := openSpool(t, t.TempDir(), 1<<20)
	now := time.Now()
	var want []string
	add := func(from, to int) {
		for i := from; i < to; i++ { // the names of the files are in no order
			id := fmt.Sprintf("req-%02d", i)
			b := batch(t, entry("org-a", id, 1, now))
			b.SpooledAt = now.Add(-time.Duration(i) * time.Second)
			b.Seal(testKey)
			putBatch(t, s, b)
			want = append(want, id)
		}
	}
	add(0, 12)
	// A batch that is written again keeps its place.
	l, first := lease(t, s), oldest(t, s)
	first.Attempts++
	first.Seal(testKey)
	if err := l.Update(context.Background(), first); err != nil {
		t.Fatal(err)
	}
	s = restart()
	add(12, 15)
	if got := requestIDs(t, restart()); !reflect.DeepEqual(got, want) {
		t.Fatalf("after a restart the oldest is not first: %v", got)
	}
}

func oldest(t *testing.T, s Spool) *Batch {
	t.Helper()
	got, err := s.Oldest(context.Background(), 1)
	if err != nil || len(got) != 1 || got[0].Batch == nil {
		t.Fatalf("the oldest batch: %+v, %v", got, err)
	}
	return got[0].Batch
}

// The gateway is killed while it sends the oldest batch that the disk gives. The
// control plane may have that one, so the next gateway has to know which it was.
func TestTheBatchThatWasBeingSentIsFoundAfterAKill(t *testing.T) {
	for name, unreadable := range map[string]bool{"written in another order than their times": false, "the disk does not give the oldest": true} {
		t.Run(name, func(t *testing.T) {
			path, now := t.TempDir(), time.Now()
			s, restart := openSpool(t, path, 1<<20)
			for i, id := range []string{"req-1", "req-2", "req-3"} {
				b := batch(t, entry("org-a", id, 1, now))
				b.SpooledAt = now.Add(-time.Duration(i) * time.Second)
				b.Seal(testKey)
				putBatch(t, s, b)
			}
			file := filepath.Join(path, "logs", statedir.Name(oldest(t, s).ID)+".rec")
			if unreadable {
				if err := os.Rename(file, file+".away"); err != nil {
					t.Fatal(err)
				}
				if err := os.Mkdir(file, 0o700); err != nil {
					t.Fatal(err)
				}
			}
			sent := oldest(t, s)
			if err := lease(t, s).Sending(context.Background(), sent.ID); err != nil {
				t.Fatal(err)
			}
			if unreadable {
				if err := errors.Join(os.Remove(file), os.Rename(file+".away", file)); err != nil {
					t.Fatal(err)
				}
			}
			s = restart()
			ids, err := s.Unsure(context.Background())
			if err != nil || !slices.Contains(ids, sent.ID) {
				t.Errorf("the next gateway takes %d batches for those that the control plane may have (%v), and not the one that was on its way", len(ids), err)
			}
			if got := requestIDs(t, s); !reflect.DeepEqual(got, []string{"req-1", "req-2", "req-3"}) {
				t.Errorf("the spool holds %v after it", got)
			}
		})
	}
}

// The header line holds the spend of every entry, so it is long as well.
func TestFolderSpoolKeepsABatchWithALongHeader(t *testing.T) {
	s, restart := openSpool(t, t.TempDir(), 64<<20)
	var entries []json.RawMessage
	for i := range MaxBatchEntries {
		raw, err := json.Marshal(map[string]any{"request_id": fmt.Sprintf("req-%d", i), "timestamp": time.Now(), "cost": 1,
			"user_id": fmt.Sprintf("%d-%s", i, strings.Repeat("u", 3000)), "metadata": map[string]string{"key_org_id": "org-a"}})
		if err != nil {
			t.Fatal(err)
		}
		entries = append(entries, raw)
	}
	putBatch(t, s, batch(t, entries...))
	if got := total(spendOf(t, restart(), "daily"), "org-a"); got != MaxBatchEntries {
		t.Fatalf("spend after a restart = %v, want %d", got, MaxBatchEntries)
	}
}

// A repeat of the same batch, and a removal that stopped half way, do not
// count its spend twice.
func TestFolderSpoolCountsABatchOnce(t *testing.T) {
	ctx := context.Background()
	path := t.TempDir()
	s, restart := openSpool(t, path, 1<<20)
	b := batch(t, entry("org-a", "req-1", 1, time.Now()))
	putBatch(t, s, b)
	putBatch(t, s, b)
	if got := requestIDs(t, s); len(got) != 1 {
		t.Fatalf("a repeated batch is there %d times", len(got))
	}

	// The notes are written, then the batch is removed. With the batch put
	// back, the folder is as a kill between the two leaves it.
	file := filepath.Join(path, "logs", statedir.Name(b.ID)+".rec")
	raw, err := os.ReadFile(file)
	if err != nil {
		t.Fatal(err)
	}
	if err := s.evict(b.ID); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(file, raw, 0o600); err != nil {
		t.Fatal(err)
	}
	s = restart()
	if got := total(spendOf(t, s, "daily"), "org-a"); got != 1 {
		t.Fatalf("spend = %v, want 1", got)
	}
	if st, err := s.Stats(ctx); err != nil || st.Pending != 0 {
		t.Fatalf("the batch that was being dropped still waits: %+v, %v", st, err)
	}

	// The notes have its spend, and the disk does not remove it.
	b = batch(t, entry("org-a", "req-2", 2, time.Now()))
	putBatch(t, s, b)
	before, err := s.Waiting(ctx)
	if err != nil {
		t.Fatal(err)
	}
	spend, err := s.tombOf(b.ID)
	if err != nil {
		t.Fatal(err)
	}
	s.bury(spend)
	s.notes.Batches = append(s.notes.Batches, b.ID)
	after, err := s.Snapshot(ctx, nil, testKey)
	if err != nil || after.Delivered(before) || total(after.Spend("daily", after.TombStart), "org-a") != 3 {
		t.Fatalf("a batch whose spend was noted: %+v, %v; want a spend of 3, and none delivered", after, err)
	}
}

// What came or went since the last Snapshot is in the next one, and a batch
// that was delivered in part leaves only the spend of the rest behind.
func TestSnapshotFollowsTheSpool(t *testing.T) {
	for name, open := range map[string]func(t *testing.T) Spool{
		"folder": func(t *testing.T) Spool { s, _ := openSpool(t, t.TempDir(), 1<<20); return s },
		"redis":  func(t *testing.T) Spool { s, _ := testStore(t, "daily", 1<<20); return s },
	} {
		t.Run(name, func(t *testing.T) {
			ctx := context.Background()
			s := open(t)
			spend := func() float64 { return total(spendOf(t, s, "daily"), "org-a") }
			first := batch(t, entry("org-a", "req-1", 1, time.Now()), entry("org-a", "req-2", 2, time.Now()))
			putBatch(t, s, first)
			if got := spend(); got != 3 {
				t.Fatalf("spend = %v, want 3", got)
			}
			putBatch(t, s, batch(t, entry("org-a", "req-3", 4, time.Now())))
			if got := spend(); got != 7 {
				t.Fatalf("spend with a second batch = %v, want 7", got)
			}
			l := lease(t, s)
			first.Fill(testKey, first.Entries[1:], nil)
			if err := l.Update(ctx, first); err != nil {
				t.Fatal(err)
			}
			if got := spend(); got != 6 {
				t.Fatalf("spend after a part was delivered = %v, want 6", got)
			}
			if err := l.Evict(ctx, first.ID); err != nil {
				t.Fatal(err)
			}
			if got := spend(); got != 6 {
				t.Fatalf("spend after the rest was dropped = %v, want 6 still", got)
			}
		})
	}
}

func TestFolderSpoolDropsNothingWhenTheDiskTakesNothing(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root writes to every folder")
	}
	path := t.TempDir()
	s, _ := openSpool(t, path, 1<<20)
	putBatch(t, s, batch(t, entry("org-a", "req-1", 1, time.Now())))
	logs := filepath.Join(path, "logs")
	if err := os.Chmod(logs, 0o500); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(logs, 0o700) })
	if evicted, err := s.Put(context.Background(), batch(t, entry("org-a", "req-2", 1, time.Now()))); evicted.Batches != 0 || err == nil {
		t.Fatalf("dropped %d batches, %v", evicted.Batches, err)
	}
	if got := requestIDs(t, s); !reflect.DeepEqual(got, []string{"req-1"}) {
		t.Fatalf("the spool holds %v, want the first batch", got)
	}
}

// The batches that are there survive one that can never fit, and a disk
// without room.
func TestFolderSpoolDropsNothingForABatchThatDoesNotFit(t *testing.T) {
	path := t.TempDir()
	s, _ := openSpool(t, path, 12<<10)
	putBatch(t, s, batch(t, entry("org-a", "req-1", 1, time.Now())))
	putBatch(t, s, batch(t, entry("org-a", "req-2", 1, time.Now())))
	big := entry("org-a", "req-big", 1, time.Now())
	big = append(big[:len(big)-1], []byte(`,"pad":"`+strings.Repeat("x", 20<<10)+`"}`)...)
	if evicted, err := s.Put(context.Background(), batch(t, big)); evicted.Batches != 0 || !errors.Is(err, ErrTooLarge) {
		t.Fatalf("dropped %d batches, %v", evicted.Batches, err)
	}
	if got := requestIDs(t, s); len(got) != 2 {
		t.Fatalf("the spool holds %v, want both", got)
	}
}

// A disk that does not answer: the caller goes on after its time.
func TestFolderSpoolReturnsWhenTheDiskDoesNotAnswer(t *testing.T) {
	s, _ := openSpool(t, t.TempDir(), 1<<20)
	disk := make(chan struct{})
	go run(context.Background(), s, func() (struct{}, error) { <-disk; return struct{}{}, nil })
	for len(s.turn) == 0 {
		time.Sleep(time.Millisecond)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancel()
	b := batch(t, entry("org-a", "req-1", 1, time.Now()))
	if _, err := s.Put(ctx, b); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("Put while the disk hangs: %v", err)
	}
	close(disk)
	putBatch(t, s, b)
}

func TestSplitKeepsPartsWithinABatch(t *testing.T) {
	small, big := json.RawMessage(`{}`), json.RawMessage(strings.Repeat("x", MaxBatchBytes/4+1))
	for name, c := range map[string]struct {
		entries []json.RawMessage
		want    []int
	}{
		"none":          {nil, nil},
		"by number":     {slices.Repeat([]json.RawMessage{small}, 2*MaxBatchEntries+1), []int{MaxBatchEntries, MaxBatchEntries, 1}},
		"by size":       {slices.Repeat([]json.RawMessage{big}, 7), []int{3, 3, 1}},
		"one too large": {[]json.RawMessage{small, slices.Concat(big, big, big, big), small}, []int{1, 1, 1}},
	} {
		var got []int
		for _, part := range Split(c.entries) {
			got = append(got, len(part))
		}
		if !slices.Equal(got, c.want) {
			t.Errorf("%s: parts of %v, want %v", name, got, c.want)
		}
	}
}

// What a read of the recorded spend asks the spool: did a batch that waited
// before it get delivered, and what do those cost that wait now. An earlier look,
// which spares reading batches again, must not show in the answer.
func TestWhatWaitsAfterEachChange(t *testing.T) {
	ctx := context.Background()
	type spool struct {
		Spool
		path string // of the folder
	}
	stores := map[string]func(t *testing.T) spool{
		"folder": func(t *testing.T) spool {
			path := t.TempDir()
			s, _ := openSpool(t, path, 1<<20)
			return spool{s, path}
		},
		"redis": func(t *testing.T) spool { s, _ := testStore(t, "daily", 1<<20); return spool{s, ""} },
	}
	under := func(change func(t *testing.T, l Lease, b *Batch) error) func(*testing.T, spool, *Batch) {
		return func(t *testing.T, s spool, b *Batch) {
			l := lease(t, s)
			defer l.Release(ctx)
			if err := change(t, l, b); err != nil {
				t.Fatal(err)
			}
		}
	}
	for name, tc := range map[string]struct {
		change     func(*testing.T, spool, *Batch)
		delivered  bool
		spend      float64
		folderOnly bool
	}{
		"nothing": {change: func(*testing.T, spool, *Batch) {}, spend: 7},
		"another batch": {change: func(t *testing.T, s spool, _ *Batch) {
			putBatch(t, s, batch(t, entry("org-a", "req-9", 1, time.Now())))
		}, spend: 8},
		"delivered":               {change: under(func(_ *testing.T, l Lease, b *Batch) error { return l.Delivered(ctx, b.ID) }), delivered: true, spend: 4},
		"dropped, its spend kept": {change: under(func(_ *testing.T, l Lease, b *Batch) error { return l.Evict(ctx, b.ID) }), spend: 7},
		"delivered in part": {change: under(func(_ *testing.T, l Lease, b *Batch) error {
			b.Fill(testKey, b.Entries[1:], nil)
			return l.Update(ctx, b)
		}), delivered: true, spend: 6},
		"the disk does not give it": {change: func(t *testing.T, s spool, b *Batch) {
			file := filepath.Join(s.path, "logs", statedir.Name(b.ID)+".rec")
			if err := os.Remove(file); err != nil {
				t.Fatal(err)
			}
			if err := os.Mkdir(file, 0o700); err != nil {
				t.Fatal(err)
			}
		}, spend: 4, folderOnly: true},
	} {
		for kind, open := range stores {
			if tc.folderOnly && kind != "folder" {
				continue
			}
			t.Run(kind+", "+name, func(t *testing.T) {
				s := open(t)
				first := batch(t, entry("org-a", "req-1", 1, time.Now()), entry("org-a", "req-2", 2, time.Now()))
				putBatch(t, s, first)
				putBatch(t, s, batch(t, entry("org-a", "req-3", 4, time.Now())))
				before, err := s.Waiting(ctx)
				if err != nil || len(before) != 2 {
					t.Fatalf("waiting: %v, %v", before, err)
				}
				earlier, err := s.Snapshot(ctx, nil, testKey)
				if err != nil {
					t.Fatal(err)
				}
				tc.change(t, s, first)
				var raw *Raw
				for when, last := range map[string]*Raw{"the first look": nil, "a later one": earlier} {
					if last != nil && tc.folderOnly {
						continue // it has the spend from before the fault
					}
					if raw, err = s.Snapshot(ctx, last, testKey); err != nil {
						t.Fatal(err)
					}
					if got := raw.Delivered(before); got != tc.delivered {
						t.Errorf("%s: Delivered() = %v, want %v", when, got, tc.delivered)
					}
					if got := total(raw.Spend("daily", raw.TombStart), "org-a"); got != tc.spend {
						t.Errorf("%s: spend = %v, want %v", when, got, tc.spend)
					}
				}
				now, err := s.Waiting(ctx)
				if err != nil || raw.Delivered(now) {
					t.Errorf("a look does not agree with what waits: %v, %v", now, err)
				}
			})
		}
	}
	t.Run("sealed with another key", func(t *testing.T) {
		s := stores["folder"](t)
		putBatch(t, s, batch(t, entry("org-a", "req-1", 1, time.Now())))
		before, _ := s.Waiting(ctx)
		raw, err := s.Snapshot(ctx, nil, []byte("another key"))
		if err != nil || len(before) != 1 || raw.Delivered(before) || total(raw.Spend("daily", raw.TombStart), "org-a") != 0 {
			t.Errorf("it counts as delivered, or in the spend: %v, %+v, %v", before, raw, err)
		}
	})
}

func TestTheFolderHasOneLease(t *testing.T) {
	s, _ := openSpool(t, t.TempDir(), 1<<20)
	ctx := context.Background()
	first := lease(t, s)
	if l, err := s.Acquire(ctx); err != nil || l != nil {
		t.Fatalf("a second lease is %v, %v", l, err)
	}
	first.Release(ctx)
	lease(t, s)
	first.Release(ctx) // that of the first is over
	if l, err := s.Acquire(ctx); err != nil || l != nil {
		t.Fatalf("a third lease is %v, %v", l, err)
	}
}

// Which batches the webhook may have. After a restart these are also the one that the
// gateway before may have been sending; in Redis its mark says so.
func TestUnsureBatches(t *testing.T) {
	for name, open := range map[string]func(t *testing.T) (s Spool, restart func() Spool){
		"folder": func(t *testing.T) (Spool, func() Spool) {
			s, restart := openSpool(t, t.TempDir(), 1<<20)
			return s, func() Spool { return restart() }
		},
		"Redis": func(t *testing.T) (Spool, func() Spool) {
			s, _ := testStore(t, "daily", DefaultMaxBytes)
			return s, func() Spool { return s }
		},
	} {
		t.Run(name, func(t *testing.T) {
			s, restart := open(t)
			ctx, batches, names := context.Background(), map[string]*Batch{}, map[string]string{}
			for i, name := range []string{"sent in vain", "oldest never sent", "waits", "unanswered", "newest"} {
				b, _, err := NewBatch(testKey, time.Now().Add(time.Duration(i)*time.Second), []json.RawMessage{entry("org-a", name, 1, time.Now())}, nil)
				if err != nil {
					t.Fatal(err)
				}
				if name == "sent in vain" {
					b.Attempts = 2
				}
				b.Unsure = name == "unanswered"
				b.Seal(testKey)
				putBatch(t, s, b)
				batches[name], names[b.ID] = b, name
			}
			unsure := func(when string, want ...string) {
				t.Helper()
				ids, err := s.Unsure(ctx)
				if err != nil {
					t.Fatal(err)
				}
				read, err := s.Read(ctx, ids)
				if err != nil || len(read) != len(ids) {
					t.Fatalf("%s: %d of %d batches read, %v", when, len(read), len(ids), err)
				}
				var got []string
				for i, st := range read {
					if st.ID != ids[i] || st.Batch == nil || !st.Batch.Verify(testKey) || !st.Batch.Unsure {
						t.Errorf("%s: %q reads as %+v", when, names[ids[i]], st)
					}
					got = append(got, names[st.ID])
				}
				if !slices.Equal(got, want) {
					t.Errorf("%s: the webhook may have %q, want %q", when, got, want)
				}
				raw, err := s.Snapshot(ctx, nil, testKey)
				if err != nil || raw.Unsure() != (len(want) > 0) {
					t.Errorf("%s: the snapshot says %v, %v", when, raw.Unsure(), err)
				}
			}
			unsure("no answer came for one", "unanswered")

			l := lease(t, s)
			sending := func(name string) {
				t.Helper()
				if err := l.Sending(ctx, batches[name].ID); err != nil {
					t.Fatal(err)
				}
			}
			update := func(name string, unsure bool) {
				t.Helper()
				b := batches[name]
				b.Attempts, b.Unsure = b.Attempts+1, unsure
				b.Seal(testKey)
				if err := l.Update(ctx, b); err != nil {
					t.Fatal(err)
				}
			}
			sending("newest")
			unsure("one is on its way", "unanswered", "newest")
			update("newest", false)
			unsure("the webhook did not get it", "unanswered")
			sending("newest")
			update("newest", true)
			unsure("the webhook may have got it", "unanswered", "newest")
			if err := l.Delivered(ctx, batches["newest"].ID); err != nil {
				t.Fatal(err)
			}
			unsure("the webhook took it", "unanswered")
			sending("oldest never sent")
			l.Release(ctx)
			s = restart()
			if name == "folder" {
				unsure("the gateway was killed", "sent in vain", "oldest never sent", "unanswered")
			} else {
				unsure("the gateway was killed", "oldest never sent", "unanswered")
			}
			l = lease(t, s)
			for _, st := range names {
				if st != "newest" {
					if err := l.Evict(ctx, batches[st].ID); err != nil {
						t.Fatal(err)
					}
				}
			}
			unsure("all were dropped")
			if store, ok := s.(*Store); ok {
				if n, err := store.client.Redis().Exists(ctx, store.kKey()).Result(); err != nil || n != 0 {
					t.Errorf("the marks stay in Redis: %d, %v", n, err)
				}
			}
		})
	}
}
