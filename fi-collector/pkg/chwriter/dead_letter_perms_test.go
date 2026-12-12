package chwriter

import (
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"golang.org/x/sys/unix"
)

func checkDeadLetterMode(t *testing.T, path string, want os.FileMode) {
	t.Helper()
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if got := info.Mode().Perm(); got != want {
		t.Errorf("%s mode %04o, want %04o", filepath.Base(path), got, want)
	}
}

func TestDeadLetterCreationPermissions(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("requires POSIX file modes")
	}
	for _, existing := range []bool{false, true} {
		name := "new directory"
		dirMode := os.FileMode(0o700)
		if existing {
			name = "existing shared directory and files"
			dirMode = 0o750
		}
		t.Run(name, func(t *testing.T) {
			dir := filepath.Join(t.TempDir(), "rows")
			path := filepath.Join(dir, "spans.jsonl")
			files := []string{path, filepath.Join(dir, "curated_spans.jsonl")}
			if existing {
				if err := os.Mkdir(dir, 0o700); err != nil {
					t.Fatal(err)
				}
				// Set starting modes independently of the test process's umask.
				if err := os.Chmod(dir, dirMode); err != nil {
					t.Fatal(err)
				}
				for _, file := range files {
					if err := os.WriteFile(file, nil, 0o600); err != nil {
						t.Fatal(err)
					}
					if err := os.Chmod(file, 0o644); err != nil {
						t.Fatal(err)
					}
				}
			}
			w, err := New(Config{URL: "http://localhost", DeadLetterFile: path})
			if err != nil {
				t.Fatal(err)
			}
			defer w.Close()
			checkDeadLetterMode(t, dir, dirMode)
			for _, file := range files {
				if existing {
					checkDeadLetterMode(t, file, 0o600)
					// A later rotation may install a loose file before first use.
					if err := os.Chmod(file, 0o644); err != nil {
						t.Fatal(err)
					}
				} else if _, err := os.Stat(file); !errors.Is(err, os.ErrNotExist) {
					t.Fatal("dead-letter files must not be created on startup")
				}
			}

			rows := []map[string]any{{"id": 1}}
			if err := w.appendDeadLetter(rows, nil); err != nil {
				t.Fatal(err)
			}
			cause := errors.New("insert not confirmed")
			if err := w.deadLetterCurated("traces", rows, cause); !errors.Is(err, cause) || errors.Is(err, ErrDeadLetterWrite) {
				t.Fatal("curated dead-letter write failed")
			}
			checkDeadLetterMode(t, dir, dirMode)
			for _, file := range files {
				checkDeadLetterMode(t, file, 0o600)
			}
		})
	}
}

func TestNewRejectsNonCleanDeadLetterFile(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "work")
	if err := os.Mkdir(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	t.Chdir(dir)
	// Do not use filepath.Join for the configured path: it would remove the
	// very components New must reject before preparing any directory.
	for _, path := range []string{dir + "/link/../rows/spans.jsonl", "rows/./spans.jsonl", "rows//spans.jsonl", "rows/", ".//rows/spans.jsonl", "./../spans.jsonl", "./", "./.", ".", "../spans.jsonl"} {
		w, err := New(Config{URL: "http://localhost", DeadLetterFile: path})
		if w != nil {
			w.Close()
			t.Fatal("unexpected writer for a non-clean path")
		}
		if err == nil || err.Error() != "chwriter: dead_letter_file must be a clean path (no '.' or '..' components, repeated or trailing separators)" {
			t.Fatal("expected a path-independent dead-letter configuration error")
		}
	}
	if _, err := os.Stat("rows"); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("invalid configuration must not prepare a directory")
	}

	// The README quick start uses a bare relative file name. Leading "./"
	// segments name the same working directory.
	for _, tc := range []struct{ path, file string }{
		{"dead_letter.jsonl", "dead_letter.jsonl"},
		{"./dead_letter.jsonl", "dead_letter.jsonl"},
		{"./rows/spans.jsonl", "rows/spans.jsonl"},
	} {
		w, err := New(Config{URL: "http://localhost", DeadLetterFile: tc.path})
		if err != nil {
			t.Fatalf("clean relative dead-letter path %q rejected: %v", tc.path, err)
		}
		err = w.appendDeadLetter([]map[string]any{{"id": 1}}, nil)
		w.Close()
		if err != nil {
			t.Fatal(err)
		}
		if _, err := os.Stat(filepath.Join(dir, tc.file)); err != nil {
			t.Fatalf("dead-letter file for %q was not created in the working directory", tc.path)
		}
	}
}

func TestNewContinuesWhenDeadLetterModeCannotBeRestricted(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("requires POSIX file modes")
	}
	target := t.TempDir()
	if err := os.Chmod(target, 0o750); err != nil {
		t.Fatal(err)
	}
	// The startup permission check does not follow a directory symlink,
	// including when the collector runs as root.
	dir := filepath.Join(t.TempDir(), "private-marker-rows")
	if err := os.Symlink(target, dir); err != nil {
		t.Fatal(err)
	}
	var logs strings.Builder
	w, err := New(Config{
		URL:            "http://localhost",
		DeadLetterFile: filepath.Join(dir, "private-marker-spans.jsonl"),
		Logger:         slog.New(slog.NewJSONHandler(&logs, nil)),
	})
	if err != nil {
		t.Fatalf("permission tightening must not prevent startup: %v", err)
	}
	defer w.Close()
	checkDeadLetterMode(t, target, 0o750)
	out := logs.String()
	if !strings.Contains(out, `"level":"WARN"`) || !strings.Contains(out, "dead-letter directory") {
		t.Fatal("configured logger did not receive a dead-letter directory warning")
	}
	if strings.Contains(out, "private-marker") {
		t.Fatal("startup warning included a dead-letter path")
	}
	// Only the file name must not be a symlink; rows still reach a file
	// under a symlinked parent directory.
	if err := w.appendDeadLetter([]map[string]any{{"id": 1}}, nil); err != nil {
		t.Fatalf("append under a symlinked directory failed: %v", err)
	}
	checkDeadLetterMode(t, filepath.Join(target, "private-marker-spans.jsonl"), 0o600)
}

// The first append applies the startup ownership checks to the inode it
// opened. A file that is not the collector's own single-link regular file
// keeps its mode, and a symlinked file name is never followed.
func TestFirstDeadLetterAppendLeavesSharedFileModes(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("requires POSIX file modes")
	}
	rows := []map[string]any{{"id": 1}}
	looseFile := func(t *testing.T, path string) {
		t.Helper()
		if err := os.WriteFile(path, nil, 0o600); err != nil {
			t.Fatal(err)
		}
		// Set the starting mode independently of the test process's umask.
		if err := os.Chmod(path, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	newWriter := func(t *testing.T, path string, logs *strings.Builder) *Writer {
		t.Helper()
		w, err := New(Config{URL: "http://localhost", DeadLetterFile: path, Logger: slog.New(slog.NewJSONHandler(logs, nil))})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { w.Close() })
		return w
	}
	appendKeepsMode := func(t *testing.T, path, inode string) {
		t.Helper()
		var logs strings.Builder
		w := newWriter(t, path, &logs)
		checkDeadLetterMode(t, inode, 0o644)
		if err := w.appendDeadLetter(rows, nil); err != nil {
			t.Fatalf("rows must still be appended: %v", err)
		}
		checkDeadLetterMode(t, inode, 0o644)
		if info, err := os.Stat(inode); err != nil || info.Size() == 0 {
			t.Fatal("rows were not appended")
		}
		if !strings.Contains(logs.String(), "could not be restricted to 0600") {
			t.Fatal("append did not warn that the mode was left unchanged")
		}
	}

	t.Run("multiply-linked file", func(t *testing.T) {
		dir := t.TempDir()
		other := filepath.Join(dir, "other.jsonl")
		looseFile(t, other)
		path := filepath.Join(dir, "spans.jsonl")
		if err := os.Link(other, path); err != nil {
			t.Fatal(err)
		}
		appendKeepsMode(t, path, other)
	})

	t.Run("foreign owner", func(t *testing.T) {
		if os.Geteuid() != 0 {
			t.Skip("creating a file with another owner requires root")
		}
		path := filepath.Join(t.TempDir(), "spans.jsonl")
		looseFile(t, path)
		if err := os.Chown(path, 65534, 65534); err != nil {
			t.Skipf("cannot give the file another owner here: %v", err)
		}
		appendKeepsMode(t, path, path)
	})

	t.Run("symlinked file name", func(t *testing.T) {
		target := filepath.Join(t.TempDir(), "target.jsonl")
		looseFile(t, target)
		path := filepath.Join(t.TempDir(), "spans.jsonl")
		if err := os.Symlink(target, path); err != nil {
			t.Fatal(err)
		}
		var logs strings.Builder
		w := newWriter(t, path, &logs)
		if err := w.appendDeadLetter(rows, nil); !errors.Is(err, ErrDeadLetterWrite) {
			t.Fatal("append followed a symlinked dead-letter file name")
		}
		checkDeadLetterMode(t, target, 0o644)
		if info, err := os.Stat(target); err != nil || info.Size() != 0 {
			t.Fatal("rows were written through a symlinked dead-letter file name")
		}
	})

	t.Run("fifo at the file name", func(t *testing.T) {
		path := filepath.Join(t.TempDir(), "spans.jsonl")
		if err := unix.Mkfifo(path, 0o600); err != nil {
			t.Skipf("cannot create a FIFO here: %v", err)
		}
		var logs strings.Builder
		w := newWriter(t, path, &logs)
		// With no reader, a blocking open would hang here under the
		// dead-letter lock; the append must fail instead.
		if err := w.appendDeadLetter(rows, nil); !errors.Is(err, ErrDeadLetterWrite) {
			t.Fatal("append used a FIFO as the dead-letter file")
		}
	})
}

func TestRestrictOwnedModeRefusesStickyDirectory(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("requires POSIX file modes")
	}
	dir := t.TempDir()
	if err := os.Chmod(dir, 0o755|os.ModeSticky); err != nil {
		t.Fatal(err)
	}
	fd, err := unix.Open(dir, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_CLOEXEC, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer unix.Close(fd)
	if err := restrictOwnedMode(fd, unix.S_IFDIR, 0o700); !errors.Is(err, os.ErrPermission) {
		t.Fatal("a sticky shared directory must keep its mode")
	}
	info, err := os.Stat(dir)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode()&os.ModeSticky == 0 || info.Mode().Perm() != 0o755 {
		t.Errorf("sticky directory mode changed to %v", info.Mode())
	}
}
