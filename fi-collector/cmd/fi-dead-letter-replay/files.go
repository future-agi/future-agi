package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"time"

	"golang.org/x/sys/unix"
)

const (
	remainderSuffix = ".remainder"
	progressSuffix  = ".replayed"
	doneSuffix      = ".done"
	snapshotLayout  = "20060102T150405Z"
)

// snapshotName matches what --rotate makes, and the remainder of a replay of
// one, so the collector's live file is never read in place.
var snapshotName = regexp.MustCompile(`\.replay-\d{8}T\d{6}Z(\.remainder)*$`)

// snapshotPath returns the snapshot to read: with rotate, live renamed to a
// new snapshot; otherwise path itself, which must be a snapshot.
func snapshotPath(path string, rotate bool, now time.Time) (string, error) {
	abs, err := filepath.Abs(path)
	if err != nil {
		return "", err
	}
	info, err := os.Lstat(abs)
	if err != nil {
		return "", fmt.Errorf("dead-letter file: %w", err)
	}
	if !info.Mode().IsRegular() {
		return "", errors.New("dead-letter file must be a regular file (not a symlink)")
	}
	if !rotate {
		if !snapshotName.MatchString(abs) {
			return "", errors.New("--file is not a replay snapshot; pass --rotate to snapshot the live dead-letter file first")
		}
		return abs, nil
	}
	if snapshotName.MatchString(abs) {
		return "", errors.New("--rotate takes the live dead-letter file, not a snapshot")
	}
	snap := abs + ".replay-" + now.UTC().Format(snapshotLayout)
	if _, err := os.Lstat(snap); !errors.Is(err, os.ErrNotExist) {
		return "", errors.New("a snapshot of this second already exists; retry")
	}
	if err := os.Rename(abs, snap); err != nil {
		return "", fmt.Errorf("rotate: %w", err)
	}
	return snap, nil
}

// openSnapshot opens path read-only without following a symlink and takes an
// exclusive lock on it, so two replays never read the same snapshot.
func openSnapshot(path string) (*os.File, os.FileInfo, error) {
	fd, err := unix.Open(path, unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_NONBLOCK|unix.O_CLOEXEC, 0)
	if err != nil {
		return nil, nil, fmt.Errorf("open snapshot: %w", err)
	}
	f := os.NewFile(uintptr(fd), path)
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() {
		f.Close()
		return nil, nil, errors.New("snapshot must be a regular file")
	}
	if err := unix.Flock(fd, unix.LOCK_EX|unix.LOCK_NB); err != nil {
		f.Close()
		return nil, nil, errors.New("another replay is reading this snapshot")
	}
	return f, info, nil
}

// progress is what a rerun resumes from: the snapshot offset of the first
// line not yet handled, and the remainder file's size at that point (a rerun
// truncates it back, so a batch handled twice adds its lines once).
type progress struct {
	Offset         int64 `json:"offset"`
	Line           int64 `json:"line"`
	RemainderBytes int64 `json:"remainder_bytes"`
}

func loadProgress(path string) (progress, error) {
	var p progress
	info, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) {
		return p, nil
	}
	if err != nil {
		return p, err
	}
	if !info.Mode().IsRegular() || info.Size() > 4096 {
		return p, errors.New("progress file must be a small regular file")
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return p, err
	}
	if err := json.Unmarshal(b, &p); err != nil || p.Offset < 0 || p.Line < 0 || p.RemainderBytes < 0 {
		return progress{}, errors.New("progress file is malformed")
	}
	return p, nil
}

// saveProgress replaces path atomically with p.
func saveProgress(path string, p progress) error {
	b, _ := json.Marshal(p)
	tmp := path + ".tmp"
	f, err := openPrivate(tmp, os.O_WRONLY|os.O_CREATE|os.O_TRUNC)
	if err != nil {
		return err
	}
	_, err = f.Write(b)
	if err == nil {
		err = f.Sync()
	}
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	if err != nil {
		return fmt.Errorf("save progress: %w", err)
	}
	return os.Rename(tmp, path)
}

// openPrivate opens a file the tool owns: mode 0600 on creation, never
// through a symlink, only a regular file.
func openPrivate(path string, flags int) (*os.File, error) {
	f, err := os.OpenFile(path, flags|unix.O_NOFOLLOW|unix.O_NONBLOCK|unix.O_CLOEXEC, 0o600)
	if err != nil {
		return nil, err
	}
	if info, err := f.Stat(); err != nil || !info.Mode().IsRegular() {
		f.Close()
		return nil, errors.New("not a regular file")
	}
	return f, nil
}

// remainder holds the snapshot lines the run did not insert, byte for byte.
type remainder struct {
	path string
	f    *os.File
	size int64
}

// openRemainder opens the remainder file cut back to size (what the saved
// progress counted), locked like a snapshot, so it is not replayed while this
// run still appends to it.
func openRemainder(path string, size int64) (*remainder, error) {
	f, err := openPrivate(path, os.O_WRONLY|os.O_CREATE)
	if err != nil {
		return nil, fmt.Errorf("open remainder: %w", err)
	}
	if err := unix.Flock(int(f.Fd()), unix.LOCK_EX|unix.LOCK_NB); err != nil {
		f.Close()
		return nil, errors.New("open remainder: another replay holds it")
	}
	info, err := f.Stat()
	if err == nil && info.Size() < size {
		err = errors.New("remainder file is shorter than the saved progress says")
	}
	if err == nil {
		err = f.Truncate(size)
	}
	if err == nil {
		_, err = f.Seek(size, 0)
	}
	if err != nil {
		f.Close()
		return nil, fmt.Errorf("open remainder: %w", err)
	}
	return &remainder{path: path, f: f, size: size}, nil
}

func (r *remainder) add(line []byte) error {
	n, err := r.f.Write(append(line, '\n'))
	r.size += int64(n)
	return err
}

func (r *remainder) sync() error { return r.f.Sync() }

func (r *remainder) close() error { return r.f.Close() }
