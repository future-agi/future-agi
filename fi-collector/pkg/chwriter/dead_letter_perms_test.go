package chwriter

import (
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

func TestDeadLetterCreationPermissions(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("requires POSIX file modes")
	}
	for _, existing := range []bool{false, true} {
		name := "new directory"
		if existing {
			name = "existing shared directory and files"
		}
		t.Run(name, func(t *testing.T) {
			dir := filepath.Join(t.TempDir(), "rows")
			path := filepath.Join(dir, "spans.jsonl")
			wantDir := os.FileMode(0o700)
			if existing {
				wantDir = 0o750
				if err := os.Mkdir(dir, wantDir); err != nil {
					t.Fatal(err)
				}
				if err := os.Chmod(dir, wantDir); err != nil {
					t.Fatal(err)
				}
				for _, file := range []string{path, filepath.Join(dir, "curated_spans.jsonl")} {
					if err := os.WriteFile(file, nil, 0o600); err != nil {
						t.Fatal(err)
					}
					// Set the starting mode independently of the test process's umask.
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
			rows := []map[string]any{{"id": 1}}
			if err := w.appendDeadLetter(rows); err != nil {
				t.Fatal(err)
			}
			cause := errors.New("insert not confirmed")
			if err := w.deadLetterCurated("traces", rows, cause); !errors.Is(err, cause) || errors.Is(err, ErrDeadLetterWrite) {
				t.Fatal("curated dead-letter write failed")
			}
			for path, want := range map[string]os.FileMode{dir: wantDir, path: 0o600, w.curatedDeadLetterFile(): 0o600} {
				info, err := os.Stat(path)
				if err != nil {
					t.Fatal(err)
				}
				if got := info.Mode().Perm(); got != want {
					t.Errorf("%s mode %04o, want %04o", filepath.Base(path), got, want)
				}
			}
		})
	}
}
