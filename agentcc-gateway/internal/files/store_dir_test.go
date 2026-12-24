package files

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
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

// uploadAll uploads files of the same size for orgID until one is refused.
func uploadAll(t *testing.T, s *Store, orgID string, size int) (ids []string, refusal error) {
	t.Helper()
	for range 1000 {
		meta, err := s.UploadErr(orgID, "a", "batch", make([]byte, size))
		if err != nil {
			return ids, err
		}
		ids = append(ids, meta.ID)
	}
	t.Fatal("no upload was refused")
	return nil, nil
}

func TestDirStore_LimitsOneOrganizationAndTheWholeStore(t *testing.T) {
	const block = statedir.BlockBytes
	for _, tc := range []struct {
		name       string
		size, fits int
	}{
		{"one byte", 1, 8},
		{"exactly one block", block, 4}, // the details need a second one
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := t.TempDir()
			s, stop := openDirStore(t, path, 16*block)
			if got := s.Limits(); got.MaxOrgBytes != 8*block {
				t.Fatalf("limits %+v", got)
			}
			ids, err := uploadAll(t, s, "org-1", tc.size)
			if len(ids) != tc.fits || !errors.Is(err, ErrOrgStorageFull) {
				t.Fatalf("%d files, then %v; want %d", len(ids), err, tc.fits)
			}
			stop()

			// What an organization has stored counts after a restart too, and
			// leaves the others their room.
			s, _ = openDirStore(t, path, 16*block)
			if _, err := s.UploadErr("org-1", "b", "batch", []byte("x")); !errors.Is(err, ErrOrgStorageFull) {
				t.Fatalf("over the organization's limit: %v", err)
			}
			other, err := uploadAll(t, s, "org-2", tc.size)
			if len(other) != tc.fits || !errors.Is(err, ErrOrgStorageFull) {
				t.Fatalf("another organization has %d files, then %v; want %d", len(other), err, tc.fits)
			}
			if _, err := s.UploadErr("org-3", "d", "batch", []byte("x")); !errors.Is(err, ErrStorageFull) {
				t.Fatalf("over the store's limit: %v", err)
			}
			if n := s.Count(); n != 2*tc.fits {
				t.Fatalf("%d files, want %d: a refused one is listed", n, 2*tc.fits)
			}
			if ok, err := s.DeleteErr(ids[0], "org-1"); !ok || err != nil {
				t.Fatalf("delete: %v, %v", ok, err)
			}
			if _, err := s.UploadErr("org-1", "b", "batch", []byte("x")); err != nil {
				t.Fatalf("after a delete there is room again: %v", err)
			}
		})
	}
}

func TestDirStore_LimitsTheNumberOfFilesOfOneOrganization(t *testing.T) {
	s, _ := openDirStore(t, t.TempDir(), 1<<20)
	s.dir.LimitOwners(s.limits.MaxOrgBytes, 3)
	ids, err := uploadAll(t, s, "org-1", 1)
	if len(ids) != 3 || !errors.Is(err, ErrTooManyFiles) {
		t.Fatalf("%d files, then %v; want 3", len(ids), err)
	}
	if _, err := s.UploadErr("org-2", "a", "batch", []byte("x")); err != nil {
		t.Fatalf("another organization is refused: %v", err)
	}
}

func TestDirStore_TheLargestFileFits(t *testing.T) {
	s, _ := openDirStore(t, t.TempDir(), 64*statedir.BlockBytes)
	// JSON writes each of these bytes as six.
	name, purpose := strings.Repeat("\x01", 1024), strings.Repeat("\x01", 64)
	size := s.Limits().MaxFileBytes
	if _, err := s.UploadErr("8f14e45f-ceea-467f-a0e6-7c1b2f0f6d11", name, purpose, make([]byte, size)); err != nil {
		t.Fatalf("a file of the size that is promised (%d): %v", size, err)
	}
}

func TestDirStore_DetailsComeFromMemory(t *testing.T) {
	path := t.TempDir()
	s, _ := openDirStore(t, path, 1<<20)
	meta, err := s.UploadErr("org-1", "a", "batch", []byte("x"))
	if err != nil {
		t.Fatal(err)
	}
	if err := os.RemoveAll(filepath.Join(path, "files")); err != nil {
		t.Fatal(err)
	}
	if got, err := s.MetaErr(meta.ID, "org-1"); err != nil || got == nil || *got != *meta {
		t.Fatalf("without the disk: %+v, %v", got, err)
	}
	if got, err := s.MetaErr(meta.ID, "org-2"); err != nil || got != nil {
		t.Fatalf("another organization reads the details: %+v, %v", got, err)
	}
	if file, err := s.OpenErr(meta.ID, "org-1"); err != nil || file != nil {
		t.Fatalf("the content is gone, yet: %+v, %v", file, err)
	}
}

func TestDirStore_ACutOffFileIsAnError(t *testing.T) {
	path := t.TempDir()
	s, stop := openDirStore(t, path, 1<<20)
	meta, err := s.UploadErr("org-1", "a", "batch", []byte("the content"))
	if err != nil {
		t.Fatal(err)
	}
	record := filepath.Join(path, "files", statedir.Name(meta.ID)+".rec")
	info, err := os.Stat(record)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Truncate(record, info.Size()-1); err != nil {
		t.Fatal(err)
	}
	if file, err := s.OpenErr(meta.ID, "org-1"); err == nil || file != nil {
		t.Fatalf("opened: %+v, %v", file, err)
	}
	if file, err := s.GetErr(meta.ID, "org-1"); err == nil || file != nil {
		t.Fatalf("read: %+v, %v", file, err)
	}
	stop()

	s, _ = openDirStore(t, path, 1<<20)
	if n := s.Count(); n != 0 {
		t.Fatalf("%d files after the restart: the one that is cut off is listed", n)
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
}

func TestDirStore_AnUploadThatTheRemovalOvertakesIsRefused(t *testing.T) {
	s, _ := openDirStore(t, t.TempDir(), 1<<20)
	f := &StoredFile{OrgID: "acme", Content: []byte("words"), Meta: models.FileObject{ID: "file-1"}}
	s.mu.Lock() // the file is on the disk and not listed yet
	uploaded := make(chan error, 1)
	go func() { uploaded <- s.uploadToDir(f) }()
	for s.dir.Size(statedir.Name("file-1")) == 0 {
		time.Sleep(time.Millisecond)
	}
	if removed, _, err := s.dir.RemoveOwner("acme"); removed != 1 || err != nil {
		t.Fatalf("removed %d, %v; want the one file", removed, err)
	}
	s.mu.Unlock()
	if err := <-uploaded; !errors.Is(err, statedir.ErrOwnerRemoved) {
		t.Fatalf("the upload answered %v, want ErrOwnerRemoved", err)
	}
	if got := s.List("acme", ""); len(got) != 0 {
		t.Fatalf("a file without content is listed: %v", got)
	}
}
