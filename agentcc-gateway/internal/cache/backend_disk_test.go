package cache

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func newTestDisk(t *testing.T, dir string, limit int64) *DiskBackend {
	t.Helper()
	d, err := NewDiskBackend(dir, limit, false, time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(d.Close)
	return d
}

// diskFileSize is the size of the file that holds resp.
func diskFileSize(t *testing.T, resp *models.ChatCompletionResponse) int64 {
	t.Helper()
	data, err := json.Marshal(resp)
	if err != nil {
		t.Fatal(err)
	}
	return 16 + int64(len(data))
}

func diskHas(d *DiskBackend, key string) bool {
	_, ok := d.Get(key)
	return ok
}

// diskUsage adds up the files under dir, and counts those still being written.
func diskUsage(dir string) (total int64, temps int, err error) {
	err = filepath.WalkDir(dir, func(path string, entry os.DirEntry, walkErr error) error {
		if walkErr != nil || entry.IsDir() {
			return walkErr
		}
		info, infoErr := entry.Info()
		if errors.Is(infoErr, os.ErrNotExist) {
			return nil
		}
		if infoErr != nil {
			return infoErr
		}
		total += info.Size()
		if strings.HasSuffix(path, diskTempSuffix) {
			temps++
		}
		return nil
	})
	return total, temps, err
}

// checkDisk checks a backend without a write in progress: the index, the
// counters and the files agree, and are within the limit.
func checkDisk(t *testing.T, d *DiskBackend) {
	t.Helper()
	d.mu.RLock()
	defer d.mu.RUnlock()

	var indexed int64
	for key, e := range d.index {
		indexed += e.size
		info, err := os.Stat(e.path)
		if err != nil {
			t.Errorf("entry %q has no file: %v", key, err)
			continue
		}
		if info.Size() != e.size {
			t.Errorf("entry %q is counted as %d bytes, its file has %d", key, e.size, info.Size())
		}
	}
	used, temps, err := diskUsage(d.dir)
	if err != nil {
		t.Fatal(err)
	}
	if used != d.currentSize || indexed != d.currentSize {
		t.Errorf("counted %d bytes, the index has %d and the disk %d", d.currentSize, indexed, used)
	}
	if used > d.maxSizeBytes {
		t.Errorf("%d bytes on disk, limit %d", used, d.maxSizeBytes)
	}
	if d.reserved != 0 || temps != 0 {
		t.Errorf("%d bytes reserved and %d temporary files left", d.reserved, temps)
	}
	if len(d.writes) != 0 {
		t.Errorf("%d keys are still tracked as being written", len(d.writes))
	}
}

// holdFirstWrite starts a Set of resp under key and stops it when its file is
// about to be written. The returned function lets it finish.
func holdFirstWrite(d *DiskBackend, key string, resp *models.ChatCompletionResponse) (finish func()) {
	started, resume := make(chan struct{}), make(chan struct{})
	write := d.writeTemp
	d.writeTemp = func(dir string, data []byte) (string, error) {
		close(started)
		<-resume
		return write(dir, data)
	}
	var wg sync.WaitGroup
	wg.Go(func() { d.Set(key, resp, time.Hour) })
	<-started
	d.writeTemp = write
	return func() {
		close(resume)
		wg.Wait()
	}
}

func TestDiskCountsAWriteInProgress(t *testing.T) {
	first, second := textResp(t, 1, 6000), textResp(t, 2, 6000)
	d := newTestDisk(t, t.TempDir(), 10000)

	finish := holdFirstWrite(d, "first", first)
	d.Set("second", second, time.Hour)
	if diskHas(d, "second") {
		t.Error("a reply was stored in the room of a write in progress")
	}
	finish()
	if !diskHas(d, "first") {
		t.Error("the write in progress was not stored")
	}
	checkDisk(t, d)

	// The room is free again once the first write is an entry.
	d.Set("second", second, time.Hour)
	if diskHas(d, "first") || !diskHas(d, "second") {
		t.Error("want the first reply evicted for the second")
	}
	checkDisk(t, d)
}

func TestDiskRefusedWriteKeepsOtherEntries(t *testing.T) {
	d := newTestDisk(t, t.TempDir(), 10000)
	d.Set("small", textResp(t, 1, 100), time.Hour)

	finish := holdFirstWrite(d, "first", textResp(t, 2, 6000))
	d.Set("second", textResp(t, 3, 6000), time.Hour)
	finish()
	if !diskHas(d, "small") || !diskHas(d, "first") || diskHas(d, "second") {
		t.Errorf("small kept %v, first stored %v, second stored %v",
			diskHas(d, "small"), diskHas(d, "first"), diskHas(d, "second"))
	}
	checkDisk(t, d)
}

// A slow write that ends after a newer one of the same key is not stored.
func TestDiskLateWriteKeepsTheNewerReply(t *testing.T) {
	d := newTestDisk(t, t.TempDir(), 100000)
	newer := textResp(t, 2, 1000)

	finish := holdFirstWrite(d, "key", textResp(t, 1, 5000))
	d.Set("key", newer, time.Hour)
	checkID := func(want string) {
		t.Helper()
		got, ok := d.Get("key")
		if !ok || got.ID != want {
			t.Errorf("got %v (stored %v), want %s", got, ok, want)
		}
	}
	checkID("chatcmpl-2")
	finish()
	checkID("chatcmpl-2")
	if want := diskFileSize(t, newer); d.currentSize != want {
		t.Errorf("counted %d bytes, want the %d of the newer reply", d.currentSize, want)
	}
	checkDisk(t, d)

	// The next write of the key is stored.
	d.Set("key", textResp(t, 3, 1000), time.Hour)
	checkID("chatcmpl-3")
	checkDisk(t, d)
}

// A write that is no longer the latest must not evict the entry that replaced it.
func TestDiskLateWriteEvictsNothing(t *testing.T) {
	d := newTestDisk(t, t.TempDir(), 10000)
	number := d.beginWrite("key")
	d.Set("key", textResp(t, 2, 6000), time.Hour)
	if d.reserve("key", number, 6000) {
		t.Error("room was reserved for a write that is no longer the latest")
	}
	d.endWrite("key")
	if got, ok := d.Get("key"); !ok || got.ID != "chatcmpl-2" {
		t.Errorf("got %v (stored %v), want the newer reply", got, ok)
	}
	checkDisk(t, d)
}

func TestDiskDeleteDropsAWriteInProgress(t *testing.T) {
	for _, stored := range []bool{false, true} {
		t.Run(fmt.Sprintf("stored=%v", stored), func(t *testing.T) {
			d := newTestDisk(t, t.TempDir(), 100000)
			if stored {
				d.Set("key", textResp(t, 1, 1000), time.Hour)
			}

			finish := holdFirstWrite(d, "key", textResp(t, 2, 1000))
			d.Delete("key")
			finish()
			if diskHas(d, "key") || d.currentSize != 0 {
				t.Errorf("a deleted key came back, %d bytes counted", d.currentSize)
			}
			checkDisk(t, d)

			d.Set("key", textResp(t, 3, 1000), time.Hour)
			if !diskHas(d, "key") {
				t.Error("a write after the delete was not stored")
			}
			checkDisk(t, d)
		})
	}
}

// The file of a dropped write takes its room until it can be removed.
func TestDiskCountsADroppedWriteThatCannotBeRemoved(t *testing.T) {
	resp := textResp(t, 1, 6000)
	d := newTestDisk(t, t.TempDir(), 10000)
	finish := holdFirstWrite(d, "key", resp)
	d.Delete("key")
	d.remove = func(string) error { return os.ErrPermission }
	finish()
	if want := diskFileSize(t, resp); d.currentSize != want || d.reserved != 0 {
		t.Errorf("counted %d bytes and reserved %d, want %d and 0", d.currentSize, d.reserved, want)
	}
	if diskHas(d, "key") {
		t.Error("a deleted key came back")
	}

	d.remove = os.Remove
	d.cleanupExpired()
	if d.currentSize != 0 {
		t.Errorf("%d bytes counted after the cleanup", d.currentSize)
	}
	checkDisk(t, d)
}

func TestDiskReplaceCorrectsTheTotal(t *testing.T) {
	d := newTestDisk(t, t.TempDir(), 10000)
	other := textResp(t, 1, 3000)
	d.Set("other", other, time.Hour)

	// 5500 bytes fit beside the other entry only when the old file goes first.
	for _, n := range []int{100, 2000, 500, 5000, 5500, 100} {
		resp := textResp(t, 2, n)
		d.Set("key", resp, time.Hour)
		if !diskHas(d, "key") || !diskHas(d, "other") {
			t.Fatalf("%d bytes of text: key stored %v, other kept %v", n, diskHas(d, "key"), diskHas(d, "other"))
		}
		if want := diskFileSize(t, other) + diskFileSize(t, resp); d.currentSize != want {
			t.Errorf("%d bytes of text: counted %d, want %d", n, d.currentSize, want)
		}
		checkDisk(t, d)
	}
}

func TestDiskEvictsTheLeastRecentlyUsed(t *testing.T) {
	size := diskFileSize(t, textResp(t, 1, 1000))
	d := newTestDisk(t, t.TempDir(), 3*size)
	for i, key := range []string{"a", "b", "c"} {
		d.Set(key, textResp(t, i, 1000), time.Hour)
	}
	checkDisk(t, d)
	if len(d.index) != 3 {
		t.Fatalf("%d entries, want the 3 that fit exactly", len(d.index))
	}

	d.Get("a")
	d.Set("d", textResp(t, 4, 1000), time.Hour)
	if diskHas(d, "b") || !diskHas(d, "a") || !diskHas(d, "c") || !diskHas(d, "d") {
		t.Error("want only the least recently used entry evicted")
	}
	checkDisk(t, d)
}

func TestDiskSkipsAReplyLargerThanTheLimit(t *testing.T) {
	d := newTestDisk(t, t.TempDir(), 5000)
	d.Set("a", textResp(t, 1, 100), time.Hour)
	d.Set("b", textResp(t, 2, 100), time.Hour)

	d.Set("big", textResp(t, 3, 6000), time.Hour)
	if diskHas(d, "big") || !diskHas(d, "a") || !diskHas(d, "b") {
		t.Errorf("big stored %v, a kept %v, b kept %v", diskHas(d, "big"), diskHas(d, "a"), diskHas(d, "b"))
	}
	checkDisk(t, d)

	// A refresh that no longer fits must not leave the old answer.
	d.Set("a", textResp(t, 1, 6000), time.Hour)
	if diskHas(d, "a") || !diskHas(d, "b") {
		t.Errorf("stale a served %v, b kept %v", diskHas(d, "a"), diskHas(d, "b"))
	}
	checkDisk(t, d)
}

func TestDiskFailedWriteGivesItsRoomBack(t *testing.T) {
	const key = "abcd-failed"
	for _, tc := range []struct {
		name string
		// fail makes writes of key fail, and returns how to undo that.
		fail func(t *testing.T, d *DiskBackend) (undo func())
	}{
		{"directory", func(t *testing.T, d *DiskBackend) func() {
			path := filepath.Join(d.dir, "ab")
			if err := os.WriteFile(path, nil, 0o644); err != nil {
				t.Fatal(err)
			}
			return func() { os.Remove(path) }
		}},
		{"write", func(_ *testing.T, d *DiskBackend) func() {
			write := d.writeTemp
			d.writeTemp = func(string, []byte) (string, error) { return "", errors.New("no space left") }
			return func() { d.writeTemp = write }
		}},
		{"rename", func(t *testing.T, d *DiskBackend) func() {
			path := d.keyPath(key)
			if err := os.MkdirAll(path, 0o755); err != nil {
				t.Fatal(err)
			}
			return func() { os.Remove(path) }
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			resp := textResp(t, 1, 3000)
			d := newTestDisk(t, t.TempDir(), 10000)
			d.Set("other", textResp(t, 2, 3000), time.Hour)

			undo := tc.fail(t, d)
			for range 5 {
				d.Set(key, resp, time.Hour)
			}
			if diskHas(d, key) || !diskHas(d, "other") {
				t.Errorf("failed write stored %v, other kept %v", diskHas(d, key), diskHas(d, "other"))
			}
			checkDisk(t, d)

			undo()
			d.Set(key, resp, time.Hour)
			if !diskHas(d, key) || !diskHas(d, "other") {
				t.Errorf("after the failures: stored %v, other kept %v", diskHas(d, key), diskHas(d, "other"))
			}
			checkDisk(t, d)
		})
	}
}

func TestDiskFailedRefreshKeepsTheEntry(t *testing.T) {
	d := newTestDisk(t, t.TempDir(), 10000)
	d.Set("key", textResp(t, 1, 1000), time.Hour)
	d.writeTemp = func(string, []byte) (string, error) { return "", errors.New("no space left") }
	d.Set("key", textResp(t, 2, 1000), time.Hour)
	if got, ok := d.Get("key"); !ok || got.ID != "chatcmpl-1" {
		t.Errorf("got %v (stored %v), want the first reply", got, ok)
	}
	checkDisk(t, d)
}

func TestWriteTempFile(t *testing.T) {
	dir := t.TempDir()
	first, err := writeTempFile(dir, []byte("first"))
	if err != nil {
		t.Fatal(err)
	}
	second, err := writeTempFile(dir, []byte("second"))
	if err != nil {
		t.Fatal(err)
	}
	if first == second {
		t.Fatalf("two writes share the file %s", first)
	}
	if got, err := os.ReadFile(first); err != nil || string(got) != "first" {
		t.Errorf("read %q, %v", got, err)
	}
	if path, err := writeTempFile(filepath.Join(dir, "missing"), []byte("x")); err == nil {
		t.Errorf("wrote %s in a directory that does not exist", path)
	}
}

// A file that cannot be removed still takes its room on disk.
func TestDiskCountsAFileThatCannotBeRemoved(t *testing.T) {
	d := newTestDisk(t, t.TempDir(), 10000)
	d.Set("stuck", textResp(t, 1, 6000), time.Hour)
	size := d.currentSize

	// A directory with a file in it cannot be removed as a file can.
	path := d.keyPath("stuck")
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(path, "child"), 0o755); err != nil {
		t.Fatal(err)
	}
	d.Delete("stuck")
	if diskHas(d, "stuck") {
		t.Error("a deleted entry was served")
	}
	if d.currentSize != size {
		t.Errorf("counted %d bytes, want the %d of the file that is still there", d.currentSize, size)
	}
	d.Set("other", textResp(t, 2, 6000), time.Hour)
	if diskHas(d, "other") {
		t.Error("a reply was stored in room that is not free")
	}

	if err := os.RemoveAll(path); err != nil {
		t.Fatal(err)
	}
	d.cleanupExpired()
	checkDisk(t, d)
	d.Set("other", textResp(t, 2, 6000), time.Hour)
	if !diskHas(d, "other") {
		t.Error("the room was not free after the cleanup")
	}
	checkDisk(t, d)
}

// A reader that found an old entry must not remove the one that replaced it.
func TestDiskRemovesOnlyTheEntryThatWasRead(t *testing.T) {
	d := newTestDisk(t, t.TempDir(), 10000)
	d.Set("key", textResp(t, 1, 100), time.Hour)
	old := d.index["key"]
	d.Set("key", textResp(t, 2, 100), time.Hour)

	d.removeEntry("key", old)
	if !diskHas(d, "key") {
		t.Error("the new entry was removed")
	}
	d.removeEntry("key", d.index["key"])
	if diskHas(d, "key") || d.currentSize != 0 {
		t.Errorf("entry kept, %d bytes counted", d.currentSize)
	}
	checkDisk(t, d)
}

func TestDiskExpiredEntriesGiveTheirBytesBack(t *testing.T) {
	d := newTestDisk(t, t.TempDir(), 100000)
	d.Set("live", textResp(t, 1, 100), time.Hour)
	want := d.currentSize
	d.Set("read", textResp(t, 2, 1000), time.Millisecond)
	d.Set("unread", textResp(t, 3, 1000), time.Millisecond)
	time.Sleep(5 * time.Millisecond)

	if diskHas(d, "read") {
		t.Error("expired entry served")
	}
	d.cleanupExpired()
	if d.currentSize != want || !diskHas(d, "live") {
		t.Errorf("counted %d bytes, want the %d of the live entry", d.currentSize, want)
	}
	checkDisk(t, d)
}

func TestDiskRestartKeepsTheLimit(t *testing.T) {
	dir := t.TempDir()
	size := diskFileSize(t, textResp(t, 1, 1000))
	d := newTestDisk(t, dir, 10*size)
	now := time.Now()
	for i := range 4 {
		key := fmt.Sprintf("key-%d", i)
		d.Set(key, textResp(t, i, 1000), time.Hour)
		used := now.Add(time.Duration(i-10) * time.Minute)
		if err := os.Chtimes(d.keyPath(key), used, used); err != nil {
			t.Fatal(err)
		}
	}
	// Writes that a stopped process left behind.
	shard := filepath.Dir(d.keyPath("key-0"))
	for _, name := range []string{"key-9.bin.tmp", "write-123.bin.tmp"} {
		if err := os.WriteFile(filepath.Join(shard, name), make([]byte, 5000), 0o644); err != nil {
			t.Fatal(err)
		}
	}

	restarted := newTestDisk(t, dir, 2*size)
	checkDisk(t, restarted)
	for i := range 4 {
		if got, want := diskHas(restarted, fmt.Sprintf("key-%d", i)), i >= 2; got != want {
			t.Errorf("key-%d kept %v, want %v", i, got, want)
		}
	}
}

// A file that cannot be removed at start takes its room in the limit.
func TestDiskRestartCountsAFileThatCannotBeRemoved(t *testing.T) {
	// The zeros in old.bin read as an expiry long ago.
	for _, name := range []string{"write-123.bin.tmp", "old.bin"} {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			if err := os.WriteFile(filepath.Join(dir, name), make([]byte, 6000), 0o600); err != nil {
				t.Fatal(err)
			}
			// File permissions do not stop root, so the removal itself fails.
			remove := func(string) error { return os.ErrPermission }
			d, err := newDiskBackend(dir, 10000, false, time.Hour, remove)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(d.Close)
			if d.currentSize != 6000 {
				t.Errorf("counted %d bytes, want the 6000 of the file that is still there", d.currentSize)
			}

			large := textResp(t, 1, 6000)
			d.Set("large", large, time.Hour)
			if diskHas(d, "large") {
				t.Error("a reply was stored in room that is not free")
			}
			d.Set("small", textResp(t, 2, 1000), time.Hour)
			if !diskHas(d, "small") {
				t.Error("a reply that fits beside the file was not stored")
			}
			used, _, err := diskUsage(dir)
			if err != nil {
				t.Fatal(err)
			}
			if used != d.currentSize || used > d.maxSizeBytes {
				t.Errorf("%d bytes on disk, %d counted, limit %d", used, d.currentSize, d.maxSizeBytes)
			}

			d.remove = os.Remove
			d.cleanupExpired()
			d.Set("large", large, time.Hour)
			if !diskHas(d, "large") || !diskHas(d, "small") {
				t.Error("the room was not free after the cleanup")
			}
			checkDisk(t, d)
		})
	}
}

func TestDiskRestartMakesFilesPrivate(t *testing.T) {
	dir := t.TempDir()
	d := newTestDisk(t, dir, 10000)
	d.Set("key", textResp(t, 1, 100), time.Hour)
	path := d.keyPath("key")
	if err := os.Chmod(path, 0o644); err != nil {
		t.Fatal(err)
	}

	restarted := newTestDisk(t, dir, 10000)
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if got := info.Mode().Perm(); got != 0o600 {
		t.Errorf("file mode %o, want 600", got)
	}
	if !diskHas(restarted, "key") {
		t.Error("the entry was not kept")
	}
	checkDisk(t, restarted)
}

// Many writers, readers and deletes share a cache that is always full, and some
// writes fail. At each write, the files on disk are within the limit.
func TestDiskConcurrentUseKeepsTheLimit(t *testing.T) {
	const (
		workers = 16
		rounds  = 60
		keys    = 12
		limit   = 8000
	)
	// Two replies of a different size for each key. The first has the id of the
	// key, and the second that id plus keys.
	var names [keys]string
	var replies [2 * keys]*models.ChatCompletionResponse
	for i := range names {
		names[i] = fmt.Sprintf("%02d%02d-key", i, i)
	}
	for i := range replies {
		replies[i] = textResp(t, i, 200+(i*700)%3000)
	}

	d := newTestDisk(t, t.TempDir(), limit)
	write := d.writeTemp
	var writes atomic.Int64
	d.writeTemp = func(dir string, data []byte) (string, error) {
		if writes.Add(1)%7 == 0 {
			return "", errors.New("no space left")
		}
		tmp, err := write(dir, data)

		// No file is moved or evicted while the lock is held, and each one is
		// in the index or has a reservation.
		d.mu.RLock()
		defer d.mu.RUnlock()
		used, _, usageErr := diskUsage(d.dir)
		if usageErr != nil {
			t.Errorf("read the disk usage: %v", usageErr)
		}
		if counted := d.currentSize + d.reserved; used > counted || counted > limit {
			t.Errorf("%d bytes on disk, %d counted, limit %d", used, counted, limit)
		}
		return tmp, err
	}

	var wg sync.WaitGroup
	for worker := range workers {
		wg.Go(func() {
			for round := range rounds {
				n := worker*7 + round
				key := n % keys
				switch {
				case round%4 == 2:
					want := [2]string{replies[key].ID, replies[key+keys].ID}
					if got, ok := d.Get(names[key]); ok && got.ID != want[0] && got.ID != want[1] {
						t.Errorf("key %s has the reply %s", names[key], got.ID)
					}
				case n%11 == 0:
					d.Delete(names[key])
				default:
					d.Set(names[key], replies[key+keys*(round%2)], time.Hour)
				}
			}
		})
	}
	wg.Wait()
	checkDisk(t, d)

	// No room was lost: a reply that needs almost all of it is stored.
	d.writeTemp = write
	d.Set("large", textResp(t, 99, 7000), time.Hour)
	if !diskHas(d, "large") {
		t.Error("a reply that fits in the limit was not stored")
	}
	checkDisk(t, d)
}
