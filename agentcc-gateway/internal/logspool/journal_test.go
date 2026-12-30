package logspool

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

func openJournal(t *testing.T, path string, maxBytes int64) *Journal {
	t.Helper()
	j, err := OpenJournal(statedir.Share{Path: path, MaxBytes: maxBytes})
	if err != nil {
		t.Fatal(err)
	}
	return j
}

// done is Done, seen on the disk.
func done(j *Journal, ids ...string) {
	j.Done(ids)
	j.Flush(context.Background())
}

func recoverTo(t *testing.T, j *Journal, s Spool) int {
	t.Helper()
	recovered, err := j.Recover(context.Background(), s, testKey)
	if err != nil {
		t.Fatal(err)
	}
	return recovered.Logs
}

// add is Add, seen on the disk: Add itself stops waiting after journalWait.
func add(j *Journal, ids ...string) {
	for _, id := range ids {
		j.Add(id, entry("org-a", id, 1, time.Now()))
	}
	j.Flush(context.Background())
}

func parts(t *testing.T, path string) int {
	t.Helper()
	files, err := filepath.Glob(filepath.Join(path, "*"+journalSuffix))
	if err != nil {
		t.Fatal(err)
	}
	return len(files)
}

// Nothing closes a journal before the next one opens: that is what a kill
// leaves.
func TestJournalGivesTheNextGatewayWhatWaitedInMemory(t *testing.T) {
	path := t.TempDir()
	s, _ := openSpool(t, t.TempDir(), 1<<20)
	j := openJournal(t, path, 1<<20)
	add(j, "req-1", "req-2", "req-3", "req-4")
	done(j, "req-2", "not-in-it")
	add(j, "req-3") // the same request once more: its last entry counts

	next := openJournal(t, path, 1<<20)
	if n := recoverTo(t, next, s); n != 3 {
		t.Fatalf("recovered %d logs, want 3", n)
	}
	if got := requestIDs(t, s); !reflect.DeepEqual(got, []string{"req-1", "req-3", "req-4"}) {
		t.Fatalf("the spool got %v", got)
	}
	if got := total(spendOf(t, s, "daily"), "org-a"); got != 3 {
		t.Fatalf("spend = %v, want 3", got)
	}
	if n := parts(t, path); n != 0 {
		t.Fatalf("%d parts left after the recovery", n)
	}
	if n := recoverTo(t, openJournal(t, path, 1<<20), s); n != 0 {
		t.Fatalf("a second start recovered %d logs again", n)
	}
}

func TestJournalIsEmptyWhenEveryLogLeftTheMemory(t *testing.T) {
	path := t.TempDir()
	j := openJournal(t, path, 1<<20)
	for round := 0; round < 3; round++ {
		add(j, "req-1", "req-2")
		done(j, "req-1")
		if n := parts(t, path); n != 1 {
			t.Fatalf("%d parts while a log waits, want 1", n)
		}
		done(j, "req-2")
		if n := parts(t, path); n != 0 || j.bytes != 0 {
			t.Fatalf("%d parts and %d bytes when none waits", n, j.bytes)
		}
	}
}

func TestJournalSkipsALineCutOffByTheKill(t *testing.T) {
	path := t.TempDir()
	s, _ := openSpool(t, t.TempDir(), 1<<20)
	add(openJournal(t, path, 1<<20), "req-1", "req-2")
	files, _ := filepath.Glob(filepath.Join(path, "*"+journalSuffix))
	raw, err := os.ReadFile(files[0])
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(files[0], raw[:len(raw)-30], 0o600); err != nil {
		t.Fatal(err)
	}
	if n := recoverTo(t, openJournal(t, path, 1<<20), s); n != 1 {
		t.Fatalf("recovered %d logs, want the whole one", n)
	}
}

// A long outage: many parts, the limit, and room again when it ends.
func TestJournalStopsAtItsLimitAndGoesOnWhenThereIsRoom(t *testing.T) {
	path := t.TempDir()
	const limit = 3 * journalPartBytes
	j := openJournal(t, path, limit)
	pad := strings.Repeat("x", 1<<20)
	var ids []string
	for i := 0; i < 20; i++ {
		id := fmt.Sprintf("req-%d", i)
		ids = append(ids, id)
		j.Add(id, []byte(`{"request_id":"`+id+`","pad":"`+pad+`"}`))
		j.Flush(context.Background()) // one write each, also on a slow disk
	}
	if j.bytes > limit || parts(t, path) != 3 || !j.lossy {
		t.Fatalf("%d bytes in %d parts, limit %d, lossy %v", j.bytes, parts(t, path), limit, j.lossy)
	}
	done(j, ids[:5]...)
	add(j, "req-late")
	if j.lossy || j.holder["req-late"] == nil {
		t.Fatal("no copy of a new log although there is room again")
	}
	done(j, append(ids, "req-late")...)
	if parts(t, path) != 0 {
		t.Fatalf("%d parts left", parts(t, path))
	}
}

func TestJournalKeepsWhatTheSpoolDidNotTake(t *testing.T) {
	path := t.TempDir()
	add(openJournal(t, path, 1<<20), "req-1")
	full, _ := openSpool(t, t.TempDir(), 10)
	if _, err := openJournal(t, path, 1<<20).Recover(context.Background(), full, testKey); err == nil {
		t.Fatal("no error from a spool that takes nothing")
	}
	s, _ := openSpool(t, t.TempDir(), 1<<20)
	if n := recoverTo(t, openJournal(t, path, 1<<20), s); n != 1 {
		t.Fatalf("the next start recovered %d logs, want 1", n)
	}
}

// A start that was killed itself: the spool has the batch, and the part is
// still there.
func TestARecoveryThatIsRepeatedSpoolsNothingTwice(t *testing.T) {
	path := t.TempDir()
	s, _ := openSpool(t, t.TempDir(), 1<<20)
	add(openJournal(t, path, 1<<20), "req-1", "req-2")
	files, _ := filepath.Glob(filepath.Join(path, "*"+journalSuffix))
	left, err := os.ReadFile(files[0])
	if err != nil {
		t.Fatal(err)
	}
	for range 2 {
		if err := os.WriteFile(files[0], left, 0o600); err != nil {
			t.Fatal(err)
		}
		recoverTo(t, openJournal(t, path, 1<<20), s)
	}
	if got := requestIDs(t, s); !reflect.DeepEqual(got, []string{"req-1", "req-2"}) {
		t.Fatalf("the spool holds %v", got)
	}
}

// Thousands of logs waited: no batch is larger than the webhook takes.
func TestRecoveredBatchesAreNoLargerThanASend(t *testing.T) {
	path := t.TempDir()
	s, _ := openSpool(t, t.TempDir(), 64<<20)
	j := openJournal(t, path, 64<<20)
	pad := strings.Repeat("x", 100<<10)
	for i := range 90 {
		id := fmt.Sprintf("req-%d", i)
		j.Add(id, []byte(`{"request_id":"`+id+`","pad":"`+pad+`"}`))
	}
	j.Flush(context.Background())
	if n := recoverTo(t, openJournal(t, path, 64<<20), s); n != 90 {
		t.Fatalf("recovered %d logs, want 90", n)
	}
	batches, err := s.Oldest(context.Background(), 100)
	if err != nil {
		t.Fatal(err)
	}
	for _, st := range batches {
		if body, _ := st.Batch.Body(); len(body) > MaxBatchBytes+1<<10 {
			t.Errorf("a batch of %d bytes", len(body))
		}
	}
}

// One part is not readable: it is kept beside the others, and they count.
func TestAnUnreadableJournalPartDoesNotHoldTheOthersUp(t *testing.T) {
	path := t.TempDir()
	s, _ := openSpool(t, t.TempDir(), 1<<20)
	if err := os.WriteFile(filepath.Join(path, "00000000000000000001"+journalSuffix), []byte("no\nlog\nat all\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(path, "00000000000000000002"+journalSuffix), 0o700); err != nil { // no read at all
		t.Fatal(err)
	}
	add(openJournal(t, path, 1<<20), "req-1")
	if n := recoverTo(t, openJournal(t, path, 1<<20), s); n != 1 {
		t.Fatalf("recovered %d logs, want 1", n)
	}
	aside, _ := filepath.Glob(filepath.Join(path, "*"+journalAsideSuffix))
	if len(aside) != 2 || parts(t, path) != 0 {
		t.Fatalf("%d parts set aside and %d left, want 2 and 0", len(aside), parts(t, path))
	}
}

// A disk that does not answer: the first call waits a moment, the next do not.
func TestTheJournalDoesNotHoldCallsUp(t *testing.T) {
	path := t.TempDir()
	j := openJournal(t, path, 1<<20)
	j.mu.Lock()
	j.idle = make(chan struct{}) // the one that writes is stuck
	j.mu.Unlock()
	start := time.Now()
	j.Add("req-1", entry("org-a", "req-1", 1, time.Now()))
	if took := time.Since(start); took < journalWait || took > 20*journalWait {
		t.Fatalf("the first call waited %v, want about %v", took, journalWait)
	}
	start = time.Now()
	for i := range 100 {
		id := fmt.Sprintf("req-more-%d", i)
		j.Add(id, entry("org-a", id, 1, time.Now()))
	}
	if took := time.Since(start); took > journalWait {
		t.Fatalf("100 more calls waited %v together", took)
	}
	go j.work() // it answers again
	done(j, "req-1")
	next := openJournal(t, path, 1<<20)
	s, _ := openSpool(t, t.TempDir(), 1<<20)
	if n := recoverTo(t, next, s); n != 100 {
		t.Fatalf("%d copies once the disk answers, want 100", n)
	}
}

func TestNoJournalIsNoCopy(t *testing.T) {
	var j *Journal
	j.Add("req-1", nil)
	j.Done([]string{"req-1"})
	j.Flush(context.Background())
}

// The recovery says what it cost, as a batch that is spooled later does.
func TestARecoveryThatMakesRoomSaysWhatItDropped(t *testing.T) {
	path := t.TempDir()
	s, _ := openSpool(t, t.TempDir(), 64<<10)
	for i := 0; ; i++ {
		b, _, err := NewBatch(testKey, time.Now(), []json.RawMessage{entry("org-b", fmt.Sprintf("old-%d-a", i), 1, time.Now()), entry("org-b", fmt.Sprintf("old-%d-b", i), 1, time.Now())}, nil)
		if err != nil {
			t.Fatal(err)
		}
		if evicted, _ := putBatch(t, s, b); evicted > 0 {
			break // it is full
		}
	}
	add(openJournal(t, path, 1<<20), "req-1", "req-2", "req-3")
	recovered, err := openJournal(t, path, 1<<20).Recover(context.Background(), s, testKey)
	if err != nil || recovered.Logs != 3 || recovered.DroppedBatches == 0 || recovered.DroppedLogs != 2*recovered.DroppedBatches {
		t.Fatalf("recovered %+v, %v; want 3 logs, and the batches that went for them", recovered, err)
	}
}

// A request and its late cost have one request id. When each comes back in a batch of
// its own, neither replaces the other.
func TestARequestAndItsLateCostComeBackInABatchEach(t *testing.T) {
	path := t.TempDir()
	s, _ := openSpool(t, t.TempDir(), 64<<20)
	j := openJournal(t, path, 64<<20)
	pad := strings.Repeat("x", MaxBatchBytes*2/3)
	j.Add("req-1", []byte(`{"request_id":"req-1","pad":"`+pad+`"}`))
	j.Add("req-1/settles", []byte(`{"request_id":"req-1","settles_request":true,"pad":"`+pad+`"}`))
	j.Flush(context.Background())
	if n := recoverTo(t, openJournal(t, path, 64<<20), s); n != 2 {
		t.Fatalf("%d logs came back, want 2", n)
	}
	if batches, err := s.Oldest(context.Background(), 10); err != nil || len(batches) != 2 {
		t.Errorf("%d batches wait (%v), want 2", len(batches), err)
	}
}
