package responses

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// openDirStore opens the store a gateway keeps in path; close it before the
// next one opens, as a restart does.
func openDirStore(t *testing.T, path string, ttl time.Duration) (*Store, func()) {
	t.Helper()
	root, err := statedir.Open(path, 1<<20)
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

func TestDirStore_ExpiredResponsesLeaveTheDisk(t *testing.T) {
	path := t.TempDir()
	s, stop := openDirStore(t, path, 50*time.Millisecond)
	s.PutBound("a", "org-1", "", []byte("a"))
	time.Sleep(60 * time.Millisecond)
	s.cleanAt = time.Time{}
	s.PutBound("b", "org-1", "", []byte("b"))
	if n := recordsOnDisk(t, path); n != 1 {
		t.Fatalf("%d responses on the disk after the clean-up, want 1", n)
	}
	stop()

	time.Sleep(60 * time.Millisecond)
	openDirStore(t, path, 50*time.Millisecond)
	if n := recordsOnDisk(t, path); n != 0 {
		t.Fatalf("%d responses on the disk after the restart, want 0", n)
	}
}

func TestDirStore_WithoutTheDiskAResponseIsStillKeptInMemory(t *testing.T) {
	path := t.TempDir()
	s, _ := openDirStore(t, path, time.Hour)
	if err := os.RemoveAll(filepath.Join(path, "responses")); err != nil {
		t.Fatal(err)
	}
	if ok, err := s.PutWithRefreshErr("a", "org-1", "upstream", []byte("a"), nil); !ok || err != nil {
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
