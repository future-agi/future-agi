package chwriter

import (
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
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
		if existing {
			name = "existing owned directory and files"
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
				if err := os.Chmod(dir, 0o755); err != nil {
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
			checkDeadLetterMode(t, dir, 0o700)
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
			if err := w.appendDeadLetter(rows); err != nil {
				t.Fatal(err)
			}
			cause := errors.New("insert not confirmed")
			if err := w.deadLetterCurated("traces", rows, cause); !errors.Is(err, cause) || errors.Is(err, ErrDeadLetterWrite) {
				t.Fatal("curated dead-letter write failed")
			}
			for _, file := range files {
				checkDeadLetterMode(t, file, 0o600)
			}
		})
	}
}

func TestNewContinuesWhenDeadLetterModeCannotBeRestricted(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("requires POSIX file modes")
	}
	dir := filepath.Join(t.TempDir(), "private-marker-rows")
	if err := os.Mkdir(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	mode := os.FileMode(0o111) // searchable, but cannot be opened for fchmod
	if os.Geteuid() == 0 {
		mode = 0o755
	}
	if err := os.Chmod(dir, mode); err != nil {
		t.Fatal(err)
	}
	if os.Geteuid() == 0 {
		// Root ignores mode bits, so use a foreign owner instead.
		if err := os.Chown(dir, 65534, -1); err != nil {
			t.Skip("cannot create a foreign-owned test directory")
		}
	} else {
		t.Cleanup(func() {
			if err := os.Chmod(dir, 0o700); err != nil {
				t.Error(err)
			}
		})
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
	checkDeadLetterMode(t, dir, mode)
	out := logs.String()
	if !strings.Contains(out, `"level":"WARN"`) || !strings.Contains(out, "dead-letter directory") {
		t.Fatal("configured logger did not receive a dead-letter directory warning")
	}
	if strings.Contains(out, "private-marker") {
		t.Fatal("startup warning included a dead-letter path")
	}
}
