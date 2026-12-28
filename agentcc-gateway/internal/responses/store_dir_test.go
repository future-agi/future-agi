package responses

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

const stateDirBytes = 1 << 20

// openDirStore opens the store a gateway keeps in path; close it before the
// next one opens, as a restart does.
func openDirStore(t *testing.T, path string, ttl time.Duration) (*Store, func()) {
	t.Helper()
	root, err := statedir.Open(path, stateDirBytes)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { root.Close() })
	dir, err := root.Dir("responses", 100)
	if err != nil {
		t.Fatal(err)
	}
	return NewDirStore(dir, ttl), func() { root.Close() }
}

func mustRead(t *testing.T, s *Store, id, orgID, want string) {
	t.Helper()
	r, err := s.GetErr(id, orgID)
	if err != nil {
		t.Fatal(err)
	}
	got := ""
	if r != nil {
		got = string(r.Body)
	}
	if got != want {
		t.Fatalf("%s of %q reads %q, want %q", id, orgID, got, want)
	}
}

func recordsOnDisk(t *testing.T, path string) int {
	t.Helper()
	files, err := filepath.Glob(filepath.Join(path, "responses", "*.rec"))
	if err != nil {
		t.Fatal(err)
	}
	return len(files)
}

func TestDirStore_ARestartKeepsResponses(t *testing.T) {
	path := t.TempDir()
	s, stop := openDirStore(t, path, time.Hour)
	s.PutBound("resp-1", "org-1", "upstream", []byte(`{"id":"resp-1"}`))
	s.PutBound("resp-1", "org-2", "", []byte(`{"id":"other"}`))
	s.PutBound("gone", "org-1", "", []byte(`{"id":"gone"}`))
	if ok, err := s.DeleteErr("gone", "org-1"); !ok || err != nil {
		t.Fatalf("delete: %v, %v", ok, err)
	}
	mustRead(t, s, "resp-1", "org-1", `{"id":"resp-1"}`)
	expires := s.Get("resp-1", "org-1").ExpiresAt
	stop()

	s, _ = openDirStore(t, path, time.Hour)
	mustRead(t, s, "resp-1", "org-1", `{"id":"resp-1"}`)
	mustRead(t, s, "resp-1", "org-2", `{"id":"other"}`)
	mustRead(t, s, "gone", "org-1", "")
	if !s.CanContinue("resp-1", "org-1", "upstream") || s.CanContinue("resp-1", "org-1", "another") || s.CanContinue("resp-1", "org-2", "upstream") {
		t.Fatal("a restart changed who may continue the response")
	}
	if got := s.Get("resp-1", "org-1").ExpiresAt; !got.Equal(expires) {
		t.Fatalf("a restart moved the expiry from %v to %v", expires, got)
	}
}

func TestDirStore_ARestartDoesNotExposeAnUncheckedAnswer(t *testing.T) {
	path := t.TempDir()
	s, stop := openDirStore(t, path, time.Hour)
	s.PutBound("streaming", "org-1", "upstream", nil)
	refresh := func(context.Context) ([]byte, error) { return nil, nil }
	s.PutWithRefresh("background", "org-1", "upstream", []byte(`{"status":"queued"}`), refresh)
	mustRead(t, s, "background", "org-1", `{"status":"queued"}`)
	stop()

	s, _ = openDirStore(t, path, time.Hour)
	for _, id := range []string{"streaming", "background"} {
		mustRead(t, s, id, "org-1", "")
		if !s.CanContinue(id, "org-1", "upstream") {
			t.Fatalf("%s cannot be continued after a restart", id)
		}
	}
}

func TestDirStore_ARestartKeepsAFinishedBackgroundAnswer(t *testing.T) {
	path := t.TempDir()
	s, stop := openDirStore(t, path, time.Hour)
	refresh := func(context.Context) ([]byte, error) { return nil, nil }
	s.PutWithRefresh("background", "org-1", "upstream", []byte(`{"status":"queued"}`), refresh)
	pending := s.Get("background", "org-1")
	done := s.Update(pending, []byte(`{"status":"completed"}`), false)
	if done == nil || string(done.Body) != `{"status":"completed"}` || done.Refresh != nil {
		t.Fatalf("Update gave %+v", done)
	}
	// A poll that began before the answer was finished gets the finished one.
	if late := s.Update(pending, []byte(`{"status":"in_progress"}`), true); late == nil || string(late.Body) != `{"status":"completed"}` {
		t.Fatalf("a late poll gave %+v", late)
	}
	stop()

	s, _ = openDirStore(t, path, time.Hour)
	mustRead(t, s, "background", "org-1", `{"status":"completed"}`)
}

type testClock struct {
	mu  sync.Mutex
	now time.Time
}

func newTestClock(start time.Time) *testClock {
	return &testClock{now: start}
}

func (c *testClock) Now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.now
}

func (c *testClock) Advance(d time.Duration) {
	c.mu.Lock()
	c.now = c.now.Add(d)
	c.mu.Unlock()
}

func TestDirStore_ExpiredResponsesLeaveWithoutACaller(t *testing.T) {
	path := t.TempDir()
	const ttl = time.Hour
	clock := newTestClock(time.Date(2026, 12, 25, 12, 0, 0, 0, time.UTC))
	s, stop := openDirStore(t, path, ttl)
	s.now = clock.Now
	s.PutBound("a", "org-1", "", []byte("a"))
	s.PutBound("b", "org-1", "", []byte("b"))
	clock.Advance(ttl + time.Second)
	s.PutBound("b", "org-1", "", []byte("again"))
	if n := recordsOnDisk(t, path); n != 2 {
		t.Fatalf("%d responses on the disk: a caller waited for the clean-up", n)
	}
	if n := s.CleanExpired(); n != 1 {
		t.Fatalf("removed %d, want 1: b is new again", n)
	}
	if n := recordsOnDisk(t, path); n != 1 {
		t.Fatalf("%d responses on the disk after the clean-up, want 1", n)
	}
	stop()

	// The start does not wait for the clean-up, and hides what has expired.
	clock.Advance(ttl + time.Second)
	s, _ = openDirStore(t, path, time.Hour)
	s.now = clock.Now
	mustRead(t, s, "b", "org-1", "")
	if n := recordsOnDisk(t, path); n != 1 {
		t.Fatalf("%d responses on the disk after the start, want 1", n)
	}
	s.PutBound("c", "org-1", "", []byte("c"))
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		s.KeepClean(ctx, time.Millisecond)
	}()
	for deadline := time.Now().Add(10 * time.Second); recordsOnDisk(t, path) != 1 || s.countForTest() != 1; time.Sleep(time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("%d responses on the disk, want only the new one", recordsOnDisk(t, path))
		}
	}
	mustRead(t, s, "c", "org-1", "c")
	cancel()
	<-done
}

func (s *Store) countForTest() int {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return len(s.responses)
}

func TestDirStore_OneOrganizationTakesHalfAtMost(t *testing.T) {
	path := t.TempDir()
	s, stop := openDirStore(t, path, time.Hour)
	body := make([]byte, stateDirBytes/8)
	for i := range 8 {
		s.PutBound(fmt.Sprint("r", i), "org-1", "", body)
	}
	kept := recordsOnDisk(t, path)
	if kept != 3 { // a header makes each a little more than an eighth
		t.Fatalf("one organization has %d responses on the disk, want 3", kept)
	}
	s.PutBound("other", "org-2", "", body)
	if n := recordsOnDisk(t, path); n != kept+1 {
		t.Fatalf("%d on the disk: another organization's response has no room", n)
	}
	for i := range 8 { // the rest is in memory
		mustRead(t, s, fmt.Sprint("r", i), "org-1", string(body))
	}
	stop()

	s, _ = openDirStore(t, path, time.Hour)
	mustRead(t, s, "other", "org-2", string(body))
	s.PutBound("new", "org-1", "", body)
	if n := recordsOnDisk(t, path); n != kept+1 {
		t.Fatalf("%d on the disk after a restart, want %d: the share is counted anew", n, kept+1)
	}
}

func TestDirStore_AReplacedAnswerDoesNotComeBack(t *testing.T) {
	path := t.TempDir()
	s, stop := openDirStore(t, path, time.Hour)
	s.PutBound("a", "org-1", "", []byte("older"))
	newer := string(make([]byte, stateDirBytes)) // has no room on the disk
	s.PutBound("a", "org-1", "", []byte(newer))
	mustRead(t, s, "a", "org-1", newer)
	stop()

	s, _ = openDirStore(t, path, time.Hour)
	mustRead(t, s, "a", "org-1", "")
}

func TestDirStore_ACutOffAnswerIsAnError(t *testing.T) {
	path := t.TempDir()
	s, _ := openDirStore(t, path, time.Hour)
	s.PutBound("a", "org-1", "", []byte("the answer"))
	record := filepath.Join(path, "responses", storeKey{orgID: "org-1", id: "a"}.recordName()+".rec")
	info, err := os.Stat(record)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Truncate(record, info.Size()-1); err != nil {
		t.Fatal(err)
	}
	if r, err := s.GetErr("a", "org-1"); !errors.Is(err, statedir.ErrDamaged) || r != nil {
		t.Fatalf("read %+v, %v", r, err)
	}
}

// What an answer said does not outlive its day because its record is damaged.
func TestDirStore_ADamagedAnswerLeavesTheDiskAfterItsTime(t *testing.T) {
	path := t.TempDir()
	const ttl = time.Hour
	s, stop := openDirStore(t, path, ttl)
	for _, id := range []string{"old", "new"} {
		s.PutBound(id, "org-1", "", []byte("the answer"))
		record := filepath.Join(path, "responses", storeKey{orgID: "org-1", id: id}.recordName()+".rec")
		if err := os.Truncate(record, 100); err != nil {
			t.Fatal(err)
		}
		written := time.Now()
		if id == "old" {
			written = written.Add(-ttl - time.Minute)
		}
		if err := os.Chtimes(record, written, written); err != nil {
			t.Fatal(err)
		}
	}
	stop()

	s, _ = openDirStore(t, path, ttl)
	aside := func() []string {
		names, err := filepath.Glob(filepath.Join(path, "responses", "unreadable", "*"))
		if err != nil {
			t.Fatal(err)
		}
		return names
	}
	if names := aside(); len(names) != 2 {
		t.Fatalf("set aside: %v, want both", names)
	}
	s.CleanExpired()
	if names := aside(); len(names) != 1 || !strings.Contains(names[0], storeKey{orgID: "org-1", id: "new"}.recordName()) {
		t.Fatalf("after the clean-up: %v, want the new one", names)
	}
}

// Each event of a stream names the response again. Only the first one and the
// checked answer are written.
func TestDirStore_AStreamedAnswerIsWrittenTwice(t *testing.T) {
	path := t.TempDir()
	s, stop := openDirStore(t, path, time.Hour)
	record := filepath.Join(path, "responses", storeKey{orgID: "org-1", id: "a"}.recordName()+".rec")
	written := func() os.FileInfo {
		t.Helper()
		info, err := os.Stat(record)
		if err != nil {
			t.Fatal(err)
		}
		return info
	}
	s.PutBound("a", "org-1", "upstream", nil) // response.created
	created := written()
	s.PutBound("a", "org-1", "upstream", nil) // response.in_progress
	if !os.SameFile(created, written()) {
		t.Error("the same id and binding were written again")
	}
	s.PutBound("a", "org-1", "other", nil)
	if os.SameFile(created, written()) {
		t.Error("another binding was not written")
	}
	s.PutBound("a", "org-1", "other", []byte("the answer"))
	s.PutBound("a", "org-1", "other", nil) // the id starts anew: the answer goes
	stop()

	s, stop = openDirStore(t, path, time.Hour)
	mustRead(t, s, "a", "org-1", "")
	if !s.CanContinue("a", "org-1", "other") {
		t.Error("the binding is lost")
	}
	s.PutBound("a", "org-1", "other", nil)
	s.PutBound("a", "org-1", "other", []byte("the answer"))
	stop()
	s, _ = openDirStore(t, path, time.Hour)
	mustRead(t, s, "a", "org-1", "the answer")
}

// The record on the disk has the time of the first writing.
func TestDirStore_AnExpiredIDIsWrittenAgain(t *testing.T) {
	path := t.TempDir()
	const ttl = time.Hour
	clock := newTestClock(time.Date(2026, 12, 25, 12, 0, 0, 0, time.UTC))
	s, stop := openDirStore(t, path, ttl)
	s.now = clock.Now
	s.PutBound("a", "org-1", "upstream", nil)
	clock.Advance(ttl + time.Second)
	s.PutBound("a", "org-1", "upstream", nil)
	stop()

	s, _ = openDirStore(t, path, ttl)
	s.now = clock.Now
	if !s.CanContinue("a", "org-1", "upstream") {
		t.Error("the response cannot be continued after the restart")
	}
}

func TestDirStore_FewResponsesWaitForEachOther(t *testing.T) {
	b := &dirBackend{}
	turns := map[*sync.Mutex]bool{}
	for i := range 2000 {
		turns[b.turn(storeKey{id: fmt.Sprint(i)}.recordName())] = true
	}
	if len(turns) < 200 {
		t.Fatalf("2000 responses share %d locks", len(turns))
	}
}

func TestDirStore_WithoutTheDiskAResponseIsStillKeptInMemory(t *testing.T) {
	path := t.TempDir()
	s, _ := openDirStore(t, path, time.Hour)
	if err := os.RemoveAll(filepath.Join(path, "responses")); err != nil {
		t.Fatal(err)
	}
	if ok, err := s.PutWithRefreshErr("a", "org-1", "upstream", "", []byte("a"), nil); !ok || err != nil {
		t.Fatalf("put: %v, %v", ok, err)
	}
	mustRead(t, s, "a", "org-1", "a")
}

func TestDirStore_AFailedDeleteCanBeRepeated(t *testing.T) {
	path := t.TempDir()
	s, _ := openDirStore(t, path, time.Hour)
	s.PutBound("a", "org-1", "", []byte("a"))
	// A folder with something in it cannot be removed as a file is.
	record := filepath.Join(path, "responses", storeKey{orgID: "org-1", id: "a"}.recordName()+".rec")
	if err := os.Rename(record, record+".aside"); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(record, "x"), 0o700); err != nil {
		t.Fatal(err)
	}
	if ok, err := s.DeleteErr("a", "org-1"); ok || err == nil {
		t.Fatalf("a response that is still on the disk counts as deleted: %v, %v", ok, err)
	}
	if err := os.RemoveAll(record); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(record+".aside", record); err != nil {
		t.Fatal(err)
	}
	if ok, err := s.DeleteErr("a", "org-1"); !ok || err != nil {
		t.Fatalf("the second try: %v, %v", ok, err)
	}
	if n := recordsOnDisk(t, path); n != 0 {
		t.Fatalf("%d records left", n)
	}
}

func TestDirStore_EachResponseOfAnOrganizationIsRemovedAndCountedOnce(t *testing.T) {
	path := t.TempDir()
	s, _ := openDirStore(t, path, time.Hour)
	refresh := func(context.Context) ([]byte, error) { return nil, nil }
	s.PutBound("finished", "acme", "account", []byte("answer"))
	s.PutBound("streaming", "acme", "account", nil)
	s.PutWithRefresh("background", "acme", "account", []byte("queued"), refresh)
	s.PutBound("other", "beta", "account", []byte("answer"))
	if got := recordsOnDisk(t, path); got != 4 {
		t.Fatalf("%d records on the disk before, want 4", got)
	}
	removed, others, err := s.RemoveOrg("acme")
	if removed != 3 || others != 0 || err != nil {
		t.Fatalf("removed %d, others %d, %v; want 3, 0 and no error", removed, others, err)
	}
	if got := recordsOnDisk(t, path); got != 1 {
		t.Fatalf("%d records on the disk after, want the one of the other organization", got)
	}
	if s.CanContinue("streaming", "acme", "account") || !s.CanContinue("other", "beta", "account") {
		t.Fatal("a response of the organization is left in memory, or another organization's is gone")
	}
}
