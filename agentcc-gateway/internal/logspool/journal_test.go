package logspool

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

func openJournal(t *testing.T, path string, maxBytes int64) *Journal {
	t.Helper()
	j, err := OpenJournal(path, maxBytes)
	if err != nil {
		t.Fatal(err)
	}
	return j
}

func recoverTo(t *testing.T, j *Journal, s Spool) int {
	t.Helper()
	n, err := j.Recover(context.Background(), s, testKey)
	if err != nil {
		t.Fatal(err)
	}
	return n
}

func add(j *Journal, ids ...string) {
	for _, id := range ids {
		j.Add(id, entry("org-a", id, 1, time.Now()))
	}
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
	j.Done([]string{"req-2", "not-in-it"})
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
		j.Done([]string{"req-1"})
		if n := parts(t, path); n != 1 {
			t.Fatalf("%d parts while a log waits, want 1", n)
		}
		j.Done([]string{"req-2"})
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
	}
	if j.bytes > limit || parts(t, path) != 3 || !j.broken {
		t.Fatalf("%d bytes in %d parts, limit %d", j.bytes, parts(t, path), limit)
	}
	j.Done(ids[:5])
	add(j, "req-late")
	if j.broken || j.holder["req-late"] == nil {
		t.Fatal("no copy of a new log although there is room again")
	}
	j.Done(append(ids, "req-late"))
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

func TestNoJournalIsNoCopy(t *testing.T) {
	var j *Journal
	j.Add("req-1", nil)
	j.Done([]string{"req-1"})
}
