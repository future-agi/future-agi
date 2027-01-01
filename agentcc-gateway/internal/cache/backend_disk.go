package cache

import (
	"bytes"
	"compress/gzip"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// diskTempSuffix ends the name of a file that is still being written.
const diskTempSuffix = ".bin.tmp"

// DiskBackend stores cached responses as files on the local filesystem.
// Uses 2-level directory sharding and atomic writes.
//
// The files never take more than maxSizeBytes, those still being written
// included: a write reserves its room first, and a response that gets no room
// is not stored.
type DiskBackend struct {
	dir             string
	maxSizeBytes    int64
	compress        bool
	cleanupInterval time.Duration
	done            chan struct{}
	writeTemp       func(dir string, data []byte) (string, error)
	remove          func(path string) error

	// mu guards the fields below, and every rename and removal of an entry's
	// file. currentSize is the size of the files in the index, and reserved
	// that of the files being written.
	mu          sync.RWMutex
	index       map[string]*diskEntry
	writes      map[string]*diskWrites
	currentSize int64
	reserved    int64
}

// diskWrites tracks the writes of one key that are in progress. It is dropped
// when the last of them ends, so keys at rest take no room.
type diskWrites struct {
	active int
	// latest is the number of the last write that began. A removal of the entry
	// takes a number too. A write with a lower number is not stored.
	latest uint64
}

// diskEntry is replaced, never changed, except for lastUsed: Get reads the
// other fields without the lock.
type diskEntry struct {
	path      string
	size      int64
	expiresAt time.Time
	lastUsed  time.Time
}

// NewDiskBackend creates a disk-based cache backend.
func NewDiskBackend(dir string, maxSizeBytes int64, compress bool, cleanupInterval time.Duration) (*DiskBackend, error) {
	return newDiskBackend(dir, maxSizeBytes, compress, cleanupInterval, os.Remove)
}

// newDiskBackend is NewDiskBackend with the function that removes files.
func newDiskBackend(dir string, maxSizeBytes int64, compress bool, cleanupInterval time.Duration, remove func(path string) error) (*DiskBackend, error) {
	if maxSizeBytes <= 0 {
		maxSizeBytes = 1 << 30 // 1GB default
	}
	if cleanupInterval <= 0 {
		cleanupInterval = 5 * time.Minute
	}
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return nil, err
	}

	d := &DiskBackend{
		dir:             dir,
		maxSizeBytes:    maxSizeBytes,
		compress:        compress,
		cleanupInterval: cleanupInterval,
		done:            make(chan struct{}),
		writeTemp:       writeTempFile,
		remove:          remove,
		index:           make(map[string]*diskEntry),
		writes:          make(map[string]*diskWrites),
	}

	// Rebuild index from existing files.
	d.rebuildIndex()
	if d.currentSize > d.maxSizeBytes {
		d.trimToLimit()
	}

	// Start background cleanup.
	go d.cleanupLoop()

	return d, nil
}

// Get retrieves a cached response from disk.
func (d *DiskBackend) Get(key string) (*models.ChatCompletionResponse, bool) {
	d.mu.RLock()
	e, ok := d.index[key]
	d.mu.RUnlock()
	if !ok {
		return nil, false
	}

	if time.Now().After(e.expiresAt) {
		d.removeEntry(key, e)
		return nil, false
	}

	data, err := os.ReadFile(e.path)
	if err != nil {
		slog.Warn("disk cache read error", "key", key, "error", err)
		d.removeEntry(key, e)
		return nil, false
	}

	// Skip 16-byte header (8 bytes expiresAt + 8 reserved).
	if len(data) < 16 {
		d.removeEntry(key, e)
		return nil, false
	}
	payload := data[16:]

	// Decompress if needed.
	if d.compress {
		gr, err := gzip.NewReader(bytes.NewReader(payload))
		if err != nil {
			slog.Warn("disk cache decompress error", "key", key, "error", err)
			return nil, false
		}
		payload, err = io.ReadAll(io.LimitReader(gr, maxCacheObjectBytes+1))
		gr.Close()
		if err != nil || int64(len(payload)) > maxCacheObjectBytes {
			slog.Warn("disk cache decompress read error", "key", key, "error", err)
			return nil, false
		}
	}

	var resp models.ChatCompletionResponse
	if err := json.Unmarshal(payload, &resp); err != nil {
		slog.Warn("disk cache unmarshal error", "key", key, "error", err)
		return nil, false
	}

	// Update lastUsed.
	d.mu.Lock()
	if ee, ok := d.index[key]; ok {
		ee.lastUsed = time.Now()
	}
	d.mu.Unlock()

	return &resp, true
}

// Set stores a response on disk with atomic write. A response larger than the
// size limit is not stored, and evicts no other entry. Neither is one whose key
// is set again or deleted while it is being written.
func (d *DiskBackend) Set(key string, resp *models.ChatCompletionResponse, ttl time.Duration) {
	if ttl <= 0 || resp == nil {
		return
	}

	number := d.beginWrite(key)
	defer d.endWrite(key)

	jsonData, err := json.Marshal(resp)
	if err != nil {
		slog.Warn("disk cache marshal error", "key", key, "error", err)
		return
	}

	var payload []byte
	if d.compress {
		var buf bytes.Buffer
		gw := gzip.NewWriter(&buf)
		gw.Write(jsonData)
		gw.Close()
		payload = buf.Bytes()
	} else {
		payload = jsonData
	}

	expiresAt := time.Now().Add(ttl)

	// Build file: 16-byte header + payload.
	header := make([]byte, 16)
	binary.BigEndian.PutUint64(header[0:8], uint64(expiresAt.Unix()))
	// Bytes 8-16: reserved (zero).

	fileData := append(header, payload...)
	fileSize := int64(len(fileData))

	// Determine file path with 2-level sharding.
	path := d.keyPath(key)
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		slog.Warn("disk cache mkdir error", "path", dir, "error", err)
		return
	}

	if !d.reserve(key, number, fileSize) {
		slog.Debug("disk cache did not store the response", "key", key, "size", fileSize)
		return
	}

	// Atomic write: temp file → rename.
	tmp, err := d.writeTemp(dir, fileData)
	if err != nil {
		d.release(tmp, fileSize)
		slog.Warn("disk cache write error", "path", path, "error", err)
		return
	}
	entry := &diskEntry{
		path:      path,
		size:      fileSize,
		expiresAt: expiresAt,
		lastUsed:  time.Now(),
	}
	if err := d.commit(key, number, tmp, entry); err != nil {
		slog.Warn("disk cache rename error", "path", path, "error", err)
	}
}

// beginWrite numbers a new write of key, which replaces those still in progress.
// The caller ends it with endWrite.
func (d *DiskBackend) beginWrite(key string) uint64 {
	d.mu.Lock()
	defer d.mu.Unlock()
	w, ok := d.writes[key]
	if !ok {
		w = &diskWrites{}
		d.writes[key] = w
	}
	w.active++
	w.latest++
	return w.latest
}

func (d *DiskBackend) endWrite(key string) {
	d.mu.Lock()
	defer d.mu.Unlock()
	w := d.writes[key]
	w.active--
	if w.active == 0 {
		delete(d.writes, key)
	}
}

// dropWritesLocked keeps the writes of key that are in progress from being stored.
func (d *DiskBackend) dropWritesLocked(key string) {
	if w, ok := d.writes[key]; ok {
		w.latest++
	}
}

// reserve sets size bytes aside for a new file of key, and evicts entries until
// they fit. It reports false when they cannot fit, or when the write with this
// number is no longer the latest. The caller ends a reservation with commit or
// release.
func (d *DiskBackend) reserve(key string, number uint64, size int64) bool {
	for {
		reserved, evicted := d.reserveOrEvict(key, number, size)
		if reserved || !evicted {
			return reserved
		}
	}
}

// reserveOrEvict is one step of reserve: it reserves the bytes when they fit, and
// evicts one entry when they do not. Each step takes the lock on its own, so that
// readers can run between two evictions.
func (d *DiskBackend) reserveOrEvict(key string, number uint64, size int64) (reserved, evicted bool) {
	d.mu.Lock()
	defer d.mu.Unlock()

	// The entry in place can be that of a newer write.
	if d.writes[key].latest != number {
		return false, false
	}
	if d.currentSize+d.reserved+size <= d.maxSizeBytes {
		d.reserved += size
		return true, false
	}
	// The entry being replaced goes first, also when the new response is too
	// large to store: the caller asked for the old one to be refreshed.
	if e, ok := d.index[key]; ok {
		return false, d.removeLocked(key, e)
	}
	// Without a chance to fit, the other entries stay.
	if d.reserved+size > d.maxSizeBytes {
		return false, false
	}
	return false, d.evictOneLocked()
}

// release gives back the reservation of a file that was not fully written, and
// removes what there is of it. tmp is empty when there is no file.
func (d *DiskBackend) release(tmp string, size int64) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.reserved -= size
	if tmp != "" {
		d.discardLocked(tmp, tmp, size)
	}
}

// commit moves a written file to its place and turns its reservation into an
// index entry. When the move fails, or the write is no longer the latest of its
// key, it removes the file and ends the reservation.
func (d *DiskBackend) commit(key string, number uint64, tmp string, e *diskEntry) error {
	d.mu.Lock()
	defer d.mu.Unlock()

	d.reserved -= e.size
	if d.writes[key].latest != number {
		d.discardLocked(tmp, tmp, e.size)
		return nil
	}
	if err := os.Rename(tmp, e.path); err != nil {
		d.discardLocked(tmp, tmp, e.size)
		return err
	}
	if old, ok := d.index[key]; ok {
		d.currentSize -= old.size
	}
	d.index[key] = e
	d.currentSize += e.size
	return nil
}

// writeTempFile writes data to a new file in dir and returns its path. The name
// is unique, so that two writes of one key do not share a file. When it fails
// with a file left to remove, it returns the path of that file too.
func writeTempFile(dir string, data []byte) (string, error) {
	f, err := os.CreateTemp(dir, "write-*"+diskTempSuffix)
	if err != nil {
		return "", err
	}
	_, err = f.Write(data)
	if closeErr := f.Close(); err == nil {
		err = closeErr
	}
	return f.Name(), err
}

// Delete removes a cache entry from disk and index. A write of the key that is in
// progress is not stored.
func (d *DiskBackend) Delete(key string) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.dropWritesLocked(key)
	if e, ok := d.index[key]; ok {
		d.removeLocked(key, e)
	}
}

// removeEntry removes e, unless a newer entry has taken its place.
func (d *DiskBackend) removeEntry(key string, e *diskEntry) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.index[key] == e {
		d.dropWritesLocked(key)
		d.removeLocked(key, e)
	}
}

// removeLocked removes an entry and its file, and reports whether the file is
// gone. A file that cannot be removed stays counted.
func (d *DiskBackend) removeLocked(key string, e *diskEntry) bool {
	d.currentSize -= e.size
	delete(d.index, key)
	return d.discardLocked(key, e.path, e.size)
}

// discardLocked removes a file that is not in the index, and reports whether it is
// gone. A file that cannot be removed still takes its room: it is counted as an
// expired entry of key, and the next cleanup tries again. A temporary file has its
// path as the key.
func (d *DiskBackend) discardLocked(key, path string, size int64) bool {
	err := d.remove(path)
	if err == nil || errors.Is(err, os.ErrNotExist) {
		return true
	}
	slog.Warn("disk cache remove error", "path", path, "error", err)
	d.index[key] = &diskEntry{path: path, size: size, lastUsed: time.Now()}
	d.currentSize += size
	return false
}

// keyPath returns the file path for a cache key with 2-level sharding.
func (d *DiskBackend) keyPath(key string) string {
	if len(key) < 4 {
		return filepath.Join(d.dir, "00", "00", key+".bin")
	}
	ext := ".bin"
	return filepath.Join(d.dir, key[0:2], key[2:4], key+ext)
}

// evictOneLocked removes the least recently used entry. Returns false if index is
// empty or the file cannot be removed.
func (d *DiskBackend) evictOneLocked() bool {
	if len(d.index) == 0 {
		return false
	}

	var oldestKey string
	var oldestTime time.Time
	first := true
	for k, e := range d.index {
		if first || e.lastUsed.Before(oldestTime) {
			oldestKey = k
			oldestTime = e.lastUsed
			first = false
		}
	}

	return d.removeLocked(oldestKey, d.index[oldestKey])
}

// trimToLimit evicts the least recently used entries until the rest fit in the
// size limit, which can be lower than when the files were written.
func (d *DiskBackend) trimToLimit() {
	keys := d.sortedByLRU()

	d.mu.Lock()
	defer d.mu.Unlock()
	for _, key := range keys {
		if d.currentSize <= d.maxSizeBytes {
			return
		}
		d.removeLocked(key, d.index[key])
	}
}

// rebuildIndex scans the disk directory and rebuilds the in-memory index.
func (d *DiskBackend) rebuildIndex() {
	now := time.Now()

	d.mu.Lock()
	defer d.mu.Unlock()

	filepath.Walk(d.dir, func(path string, info os.FileInfo, err error) error {
		if err != nil || info.IsDir() {
			return nil
		}
		size := info.Size()
		// A write that a stopped process did not finish.
		if strings.HasSuffix(path, diskTempSuffix) {
			d.discardLocked(path, path, size)
			return nil
		}
		if filepath.Ext(path) != ".bin" {
			return nil
		}

		// Extract key from filename.
		base := filepath.Base(path)
		key := base[:len(base)-len(filepath.Ext(base))]

		// Only the gateway's own user may read the file. A link is left alone,
		// as its target can be outside the cache.
		if info.Mode().IsRegular() && info.Mode().Perm()&0o077 != 0 {
			if err := os.Chmod(path, 0o600); err != nil {
				slog.Warn("disk cache chmod error", "path", path, "error", err)
			}
		}

		// Read header to get expiresAt.
		f, err := os.Open(path)
		if err != nil {
			d.discardLocked(key, path, size)
			return nil
		}
		header := make([]byte, 16)
		n, err := f.Read(header)
		f.Close()
		if err != nil || n < 16 {
			d.discardLocked(key, path, size)
			return nil
		}

		expiresAt := time.Unix(int64(binary.BigEndian.Uint64(header[0:8])), 0)
		if now.After(expiresAt) {
			d.discardLocked(key, path, size)
			return nil
		}

		d.index[key] = &diskEntry{
			path:      path,
			size:      size,
			expiresAt: expiresAt,
			lastUsed:  info.ModTime(),
		}
		d.currentSize += size
		return nil
	})

	if len(d.index) > 0 {
		slog.Info("disk cache index rebuilt", "entries", len(d.index), "total_size", d.currentSize)
	}
}

// cleanupLoop periodically removes expired entries.
func (d *DiskBackend) cleanupLoop() {
	ticker := time.NewTicker(d.cleanupInterval)
	defer ticker.Stop()
	for {
		select {
		case <-d.done:
			return
		case <-ticker.C:
			d.cleanupExpired()
		}
	}
}

func (d *DiskBackend) cleanupExpired() {
	now := time.Now()
	expired := make(map[string]*diskEntry)

	d.mu.RLock()
	for k, e := range d.index {
		if now.After(e.expiresAt) {
			expired[k] = e
		}
	}
	d.mu.RUnlock()

	for k, e := range expired {
		d.removeEntry(k, e)
	}

	if len(expired) > 0 {
		slog.Debug("disk cache cleanup", "expired", len(expired))
	}
}

// Close stops the background cleanup goroutine.
func (d *DiskBackend) Close() {
	close(d.done)
}

// sortedByLRU returns index entries sorted by lastUsed ascending (oldest first).
func (d *DiskBackend) sortedByLRU() []string {
	d.mu.RLock()
	keys := make([]string, 0, len(d.index))
	for k := range d.index {
		keys = append(keys, k)
	}
	sort.Slice(keys, func(i, j int) bool {
		return d.index[keys[i]].lastUsed.Before(d.index[keys[j]].lastUsed)
	})
	d.mu.RUnlock()
	return keys
}
