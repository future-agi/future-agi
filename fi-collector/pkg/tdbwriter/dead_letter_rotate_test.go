package tdbwriter

import (
	"bufio"
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"runtime"
	"testing"

	"golang.org/x/sys/unix"
)

func countLines(t *testing.T, path string) int {
	t.Helper()
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	n := 0
	for s := bufio.NewScanner(f); s.Scan(); {
		n++
	}
	return n
}

// A dead-letter file renamed away between writes (a replay snapshot) keeps
// the rows written before the rename; the next write starts a new file.
func TestDeadLetterReopensAfterRename(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "dead_letter.jsonl")
	w, err := New(Config{URL: "http://localhost", DeadLetterFile: path})
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	if err := w.appendDeadLetter([]map[string]any{{"id": "a"}, {"id": "b"}}); err != nil {
		t.Fatal(err)
	}
	if err := w.deadLetterCurated("traces", []map[string]any{{"id": "c"}}, nil); errors.Is(err, ErrDeadLetterWrite) {
		t.Fatal(err)
	}
	snap := path + ".replay-20261215T000000Z"
	curatedSnap := w.curatedDeadLetterFile() + ".replay-20261215T000000Z"
	if err := os.Rename(path, snap); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(w.curatedDeadLetterFile(), curatedSnap); err != nil {
		t.Fatal(err)
	}
	if err := w.appendDeadLetter([]map[string]any{{"id": "d"}}); err != nil {
		t.Fatal(err)
	}
	if err := w.deadLetterCurated("traces", []map[string]any{{"id": "e"}}, nil); errors.Is(err, ErrDeadLetterWrite) {
		t.Fatal(err)
	}
	if got := countLines(t, snap); got != 2 {
		t.Errorf("snapshot has %d lines, want 2", got)
	}
	if got := countLines(t, path); got != 1 {
		t.Errorf("new spans file has %d lines, want 1", got)
	}
	if got := countLines(t, curatedSnap); got != 1 {
		t.Errorf("curated snapshot has %d lines, want 1", got)
	}
	if got := countLines(t, w.curatedDeadLetterFile()); got != 1 {
		t.Errorf("new curated file has %d lines, want 1", got)
	}
	checkDeadLetterMode(t, path, 0o600)
}

// A file replaced at the path is not appended through the old descriptor,
// and a symlink planted there is never followed.
func TestDeadLetterReopenRefusesPlantedSymlink(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("requires POSIX symlinks")
	}
	dir := t.TempDir()
	path := filepath.Join(dir, "dead_letter.jsonl")
	w, err := New(Config{URL: "http://localhost", DeadLetterFile: path, Logger: slog.New(slog.DiscardHandler)})
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	if err := w.appendDeadLetter([]map[string]any{{"id": "a"}}); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(path, path+".old"); err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(t.TempDir(), "elsewhere.jsonl")
	if err := os.WriteFile(target, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(target, path); err != nil {
		t.Fatal(err)
	}
	if err := w.appendDeadLetter([]map[string]any{{"id": "b"}}); err == nil {
		t.Fatal("append followed a symlink planted at the dead-letter path")
	}
	if info, err := os.Stat(target); err != nil || info.Size() != 0 {
		t.Fatal("rows were written through the planted symlink")
	}
	if got := countLines(t, path+".old"); got != 1 {
		t.Errorf("renamed file has %d lines, want 1", got)
	}
}

// setMode sets a Stat_t mode, which is 16 bits wide on macOS and 32 on Linux.
func setMode[T uint16 | uint32](mode *T, v uint32) { *mode = T(v) }

func TestDeadLetterDirModeLevel(t *testing.T) {
	dir := func(uid uint32, mode uint32) unix.Stat_t {
		var st unix.Stat_t
		st.Uid = uid
		setMode(&st.Mode, unix.S_IFDIR|mode)
		return st
	}
	for _, c := range []struct {
		name string
		st   unix.Stat_t
		want slog.Level
	}{
		// A PVC root with fsGroup: root-owned, setgid, group-writable.
		{"volume mount root", dir(0, 0o2775), slog.LevelInfo},
		{"foreign owner, world-writable", dir(0, 0o777), slog.LevelWarn},
		{"foreign owner, sticky world-writable", dir(0, 0o1777), slog.LevelWarn},
		{"own directory that could not be changed", dir(65532, 0o755), slog.LevelWarn},
	} {
		t.Run(c.name, func(t *testing.T) {
			if got, _ := deadLetterDirModeLevel(c.st, 65532); got != c.want {
				t.Errorf("level %v, want %v", got, c.want)
			}
		})
	}
	var file unix.Stat_t
	file.Mode = unix.S_IFREG | 0o644
	if got, _ := deadLetterDirModeLevel(file, 65532); got != slog.LevelWarn {
		t.Errorf("a non-directory must warn, got %v", got)
	}
}
