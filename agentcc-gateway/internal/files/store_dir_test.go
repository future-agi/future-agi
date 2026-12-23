package files

import (
	"errors"
	"os"
	"path/filepath"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// openDirStore opens the store a gateway keeps in path; close it before the
// next one opens, as a restart does.
func openDirStore(t *testing.T, path string, maxBytes int64) (*Store, func()) {
	t.Helper()
	root, err := statedir.Open(path, maxBytes)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { root.Close() })
	dir, err := root.Dir("files", 100)
	if err != nil {
		t.Fatal(err)
	}
	return NewDirStore(dir), func() { root.Close() }
}

func TestDirStore_ARestartKeepsFiles(t *testing.T) {
	path := t.TempDir()
	s, stop := openDirStore(t, path, 1<<20)
	kept, err := s.UploadErr("org-1", "a.jsonl", "batch", []byte("line 1\nline 2"))
	if err != nil {
		t.Fatal(err)
	}
	gone, err := s.UploadErr("org-1", "b.jsonl", "batch", []byte("b"))
	if err != nil {
		t.Fatal(err)
	}
	if ok, err := s.DeleteErr(gone.ID, "org-1"); !ok || err != nil {
		t.Fatalf("delete: %v, %v", ok, err)
	}
	stop()

	s, _ = openDirStore(t, path, 1<<20)
	got, err := s.GetErr(kept.ID, "org-1")
	if err != nil || got == nil {
		t.Fatalf("the file is lost: %v", err)
	}
	if string(got.Content) != "line 1\nline 2" || got.Meta != *kept {
		t.Fatalf("got %q with %+v, want %+v", got.Content, got.Meta, *kept)
	}
	if other, err := s.GetErr(kept.ID, "org-2"); other != nil || err != nil {
		t.Fatalf("another org reads the file: %v, %v", other, err)
	}
	if list := s.List("org-1", ""); len(list) != 1 || list[0].ID != kept.ID {
		t.Fatalf("list after the restart: %+v", list)
	}
}

func TestDirStore_LimitsOneOrganizationAndTheWholeStore(t *testing.T) {
	const block = 4 << 10
	path := t.TempDir()
	s, stop := openDirStore(t, path, 8*block)
	if got := s.Limits(); got.MaxOrgBytes != 4*block || got.MaxFileBytes != 4*block {
		t.Fatalf("limits %+v", got)
	}
	first, err := s.UploadErr("org-1", "a", "batch", make([]byte, 4*block))
	if err != nil {
		t.Fatal(err)
	}
	stop()

	// What an organization has stored counts after a restart too.
	s, _ = openDirStore(t, path, 8*block)
	if _, err := s.UploadErr("org-1", "b", "batch", []byte("x")); !errors.Is(err, ErrOrgStorageFull) {
		t.Fatalf("over the organization's limit: %v", err)
	}
	if _, err := s.UploadErr("org-2", "c", "batch", make([]byte, 2*block)); err != nil {
		t.Fatalf("another organization is refused: %v", err)
	}
	if _, err := s.UploadErr("org-3", "d", "batch", []byte("x")); !errors.Is(err, ErrStorageFull) {
		t.Fatalf("over the store's limit: %v", err)
	}
	if n := s.Count(); n != 2 {
		t.Fatalf("%d files, want 2: a refused one is listed", n)
	}
	if ok, err := s.DeleteErr(first.ID, "org-1"); !ok || err != nil {
		t.Fatalf("delete: %v, %v", ok, err)
	}
	if _, err := s.UploadErr("org-1", "b", "batch", []byte("x")); err != nil {
		t.Fatalf("after a delete there is room again: %v", err)
	}
}

func TestDirStore_AFailedWriteIsNoUpload(t *testing.T) {
	path := t.TempDir()
	s, _ := openDirStore(t, path, 1<<20)
	if err := os.RemoveAll(filepath.Join(path, "files")); err != nil {
		t.Fatal(err)
	}
	if meta, err := s.UploadErr("org-1", "a", "batch", []byte("x")); err == nil || meta != nil {
		t.Fatalf("a file that is not on the disk was accepted: %+v", meta)
	}
	if n := s.Count(); n != 0 {
		t.Fatalf("%d files, want 0", n)
	}
	if used := s.dir.orgBytes["org-1"]; used != 0 {
		t.Fatalf("the refused file still counts %d bytes", used)
	}
}
