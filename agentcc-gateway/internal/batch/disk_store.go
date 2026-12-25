package batch

import (
	"bufio"
	"bytes"
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

const (
	diskBatchSuffix = ".batch"
	// diskTailBytes is how much of a file's end is read first for its record,
	// which is the last line of every write.
	diskTailBytes = 64 << 10
)

// DiskStore keeps the batches of a gateway without Redis in a folder: one file
// for each batch, to which every write is appended as whole lines. A write is
// up to two lines, the results it adds and then the record as it is from then
// on. The new and the ended batch are forced to the disk; what is written
// between them survives a kill of the gateway, not a power cut.
//
// One gateway uses the folder, so a batch that was running when the store is
// opened has lost its owner: it reads as failed (OwnerLost), with the results
// it had. Its other items are never run again.
type DiskStore struct {
	share         statedir.Share // may be used for as long as the store is
	maxOwnerBytes int64
	retention     time.Duration

	mu        sync.Mutex
	batches   map[string]*diskBatch
	leftovers map[string]leftover
	used      int64
	ownerUsed map[string]int64
}

// leftover is a file that takes room and has no batch that can be read: it
// cannot be read, or could not be deleted.
type leftover struct {
	size  int64 // on the disk
	until time.Time
}

type diskBatch struct {
	record    []byte
	orgID     string
	owner     string // the organization, or the key that has none
	keyed     bool   // submitted with an idempotency key
	expiresAt *time.Time
	size      int64        // the whole lines of the file
	saved     map[int]bool // whose results the file has; nil once it ended
}

// diskLine is one line of a batch's file.
type diskLine struct {
	Record  json.RawMessage         `json:"record,omitempty"`
	Results map[int]json.RawMessage `json:"results,omitempty"`
}

var _ SharedStore = (*DiskStore)(nil)

// OpenDiskStore opens the folder. The batches of one organization, or of one
// key without an organization, may take half of it. A batch that lost its owner
// is kept for retention from now on, and a file that cannot be read for
// retention since it was written.
func OpenDiskStore(share statedir.Share, retention time.Duration) (*DiskStore, error) {
	if err := os.MkdirAll(share.Path, 0o700); err != nil {
		return nil, fmt.Errorf("create the batch folder: %w", err)
	}
	names, err := os.ReadDir(share.Path)
	if err != nil {
		return nil, fmt.Errorf("read the batch folder: %w", err)
	}
	s := &DiskStore{share: share, maxOwnerBytes: share.MaxBytes / 2, retention: retention, batches: make(map[string]*diskBatch), leftovers: make(map[string]leftover), ownerUsed: make(map[string]int64)}
	for _, name := range names {
		id, ok := strings.CutSuffix(name.Name(), diskBatchSuffix)
		if !ok || !issuedBatchID(id) {
			continue
		}
		if err := s.open(id); err != nil {
			slog.Warn("a stored batch cannot be read", "batch_id", id, "error", err)
			var size int64
			written := time.Now()
			if info, err := name.Info(); err == nil {
				size, written = statedir.SizeOnDisk(info.Size()), info.ModTime()
			}
			s.leave(id, leftover{size, written.Add(retention)})
		}
	}
	return s, nil
}

func (s *DiskStore) open(id string) error {
	f, err := os.Open(s.file(id))
	if err != nil {
		return err
	}
	defer f.Close()
	raw, end, err := lastRecord(f)
	if errors.Is(err, io.EOF) {
		// The gateway stopped before it had stored the batch, so none of it ran.
		return os.Remove(s.file(id))
	}
	if err != nil {
		return err
	}
	rec, err := decodeRecord(raw)
	if err != nil {
		return err
	}
	running := rec.CompletedAt == nil
	if running {
		if raw, rec, err = s.lost(id, end, rec); err != nil {
			return err
		}
	}
	b := &diskBatch{record: raw, size: end}
	b.describe(rec)
	s.batches[id] = b
	s.count(b, statedir.SizeOnDisk(end))
	if running {
		if err := s.append(id, true, diskLine{Record: raw}); err != nil {
			slog.Warn("the end of a stored batch is not on the disk", "batch_id", id, "error", err)
		}
	}
	return nil
}

// lost is the record of a batch that was running when the last gateway
// stopped. Its counts are those of the results it has.
func (s *DiskStore) lost(id string, size int64, rec sharedRecord) ([]byte, sharedRecord, error) {
	results, err := s.results(id, size)
	if err != nil {
		return nil, rec, err
	}
	rec.Counts = Counts{}
	for _, raw := range results {
		var r Result
		if err := json.Unmarshal(raw, &r); err != nil {
			return nil, rec, err
		}
		switch r.Status {
		case "success":
			rec.Counts.Completed++
		case "error":
			rec.Counts.Failed++
		case "cancelled":
			rec.Counts.Cancelled++
		}
	}
	if rec.Status == "processing" {
		rec.Status, rec.ErrorCode = "failed", OwnerLost
	}
	if rec.ExpiresAt == nil {
		until := time.Now().Add(s.retention).UTC()
		rec.ExpiresAt = &until
	}
	raw, err := json.Marshal(rec)
	return raw, rec, err
}

// count adds more, which can be negative, to what b's owner uses. mu is held,
// but for open.
func (s *DiskStore) count(b *diskBatch, more int64) {
	s.used += more
	s.ownerUsed[b.owner] += more
	if s.ownerUsed[b.owner] == 0 {
		delete(s.ownerUsed, b.owner)
	}
}

// leave counts l, and take ends that. mu is held, but for OpenDiskStore.
func (s *DiskStore) leave(id string, l leftover) {
	s.leftovers[id] = l
	s.used += l.size
}

func (s *DiskStore) take(id string) {
	s.used -= s.leftovers[id].size
	delete(s.leftovers, id)
}

func (b *diskBatch) describe(rec sharedRecord) {
	b.orgID, b.keyed, b.expiresAt = rec.OrgID, rec.RequestHash != "", rec.ExpiresAt
	b.owner = cmp.Or(rec.OrgID, rec.KeyPrint, rec.KeyID)
}

func (b *diskBatch) expired(now time.Time) bool {
	return b.expiresAt != nil && now.After(*b.expiresAt)
}

// lastRecord reads the last record of a batch's file, and where its last whole
// line ends: a kill can leave a part of a line behind it. The error is io.EOF
// when the file has no record.
func lastRecord(f *os.File) (record []byte, end int64, err error) {
	info, err := f.Stat()
	if err != nil {
		return nil, 0, err
	}
	from := max(info.Size()-diskTailBytes, 0)
	for {
		tail := make([]byte, info.Size()-from)
		if _, err := f.ReadAt(tail, from); err != nil {
			return nil, 0, err
		}
		lines := tail[:bytes.LastIndexByte(tail, '\n')+1]
		end = from + int64(len(lines))
		for len(lines) > 0 {
			start := bytes.LastIndexByte(lines[:len(lines)-1], '\n') + 1
			if start == 0 && from > 0 {
				break // its beginning is not in this tail
			}
			var line diskLine
			if json.Unmarshal(lines[start:], &line) == nil && line.Record != nil {
				return line.Record, end, nil
			}
			lines = lines[:start]
		}
		if from == 0 {
			return nil, 0, io.EOF
		}
		from = 0
	}
}

func (s *DiskStore) Create(_ context.Context, id, _, _ string, record []byte, _, _ time.Duration) error {
	rec, err := decodeRecord(record)
	if err != nil {
		return err
	}
	b := &diskBatch{record: record, saved: make(map[int]bool)}
	b.describe(rec)
	s.mu.Lock()
	s.take(id) // the new file replaces it
	s.batches[id] = b
	s.mu.Unlock()
	if err = s.append(id, true, diskLine{Record: record}); err == nil {
		err = s.sync()
	}
	if err != nil {
		s.Remove(id)
	}
	return err
}

func (s *DiskStore) Save(_ context.Context, w Write) (bool, error) {
	rec, err := decodeRecord(w.Record)
	if err != nil {
		return false, err
	}
	s.mu.Lock()
	b := s.batches[w.ID]
	fresh := make(map[int]json.RawMessage, len(w.Results))
	for i, raw := range w.Results {
		if b != nil && !b.saved[i] {
			fresh[i] = raw
		}
	}
	s.mu.Unlock()
	lines := []diskLine{{Record: w.Record}}
	if len(fresh) > 0 {
		lines = []diskLine{{Results: fresh}, {Record: w.Record}}
	}
	if err := s.append(w.ID, w.Final, lines...); err != nil {
		return false, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	b.record = w.Record
	b.describe(rec)
	for i := range fresh {
		b.saved[i] = true
	}
	if w.Final {
		b.saved = nil
	}
	return true, nil
}

// append adds lines to a batch's file, all of them or none. Only one append of
// a batch runs at a time (Batch.publishMu).
func (s *DiskStore) append(id string, sync bool, lines ...diskLine) (err error) {
	var data []byte
	for _, line := range lines {
		raw, err := json.Marshal(line)
		if err != nil {
			return err
		}
		data = append(append(data, raw...), '\n')
	}
	s.mu.Lock()
	b := s.batches[id]
	if b == nil {
		s.mu.Unlock()
		return fmt.Errorf("batch %s is not stored", id)
	}
	at := b.size
	more := statedir.SizeOnDisk(at+int64(len(data))) - statedir.SizeOnDisk(at)
	switch {
	case s.used+more > s.share.MaxBytes:
		err = statedir.ErrFull
	case s.ownerUsed[b.owner]+more > s.maxOwnerBytes:
		err = statedir.ErrOwnerFull
	default:
		s.count(b, more)
	}
	s.mu.Unlock()
	if err != nil {
		return err
	}

	err = writeLines(s.file(id), data, at, sync)

	s.mu.Lock()
	defer s.mu.Unlock()
	if err != nil {
		s.count(b, -more)
		return err
	}
	b.size = at + int64(len(data))
	return nil
}

func writeLines(path string, data []byte, at int64, sync bool) (err error) {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY, 0o600)
	if err != nil {
		return err
	}
	defer func() {
		if closeErr := f.Close(); err == nil {
			err = closeErr
		}
	}()
	// What a kill or a failed write left behind the last whole line goes.
	if err := f.Truncate(at); err != nil {
		return err
	}
	if _, err := f.WriteAt(data, at); err != nil {
		return errors.Join(err, f.Truncate(at))
	}
	if sync {
		return f.Sync()
	}
	return nil
}

// sync makes the names in the folder survive a power cut.
func (s *DiskStore) sync() error {
	f, err := os.Open(s.share.Path)
	if err != nil {
		return err
	}
	defer f.Close()
	return f.Sync()
}

// Renew always succeeds: a batch that runs is run by this process.
func (s *DiskStore) Renew(context.Context, string, string, string, time.Duration, time.Duration) (held, cancel bool, err error) {
	return true, false, nil
}

// RequestCancel does nothing. A batch that runs is in the memory of its
// Processor before this store has it, and is stopped there.
func (s *DiskStore) RequestCancel(context.Context, string, time.Duration) error { return nil }

func (s *DiskStore) Load(_ context.Context, id string) (StoredBatch, bool, error) {
	s.mu.Lock()
	b := s.batches[id]
	if b == nil || b.expired(time.Now()) {
		s.mu.Unlock()
		return StoredBatch{}, false, nil
	}
	stored, size := b.stored(), b.size
	s.mu.Unlock()
	results, err := s.results(id, size)
	if errors.Is(err, os.ErrNotExist) {
		return StoredBatch{}, false, nil // it has just expired
	}
	stored.Results = results
	return stored, err == nil, err
}

// Record is a batch without its results, from memory. It is not found when the
// store has none, and expired when the batch is about to go.
func (s *DiskStore) Record(id string) (stored StoredBatch, found, expired bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	b := s.batches[id]
	if b == nil {
		return StoredBatch{}, false, false
	}
	return b.stored(), true, b.expired(time.Now())
}

// stored is b without its results. Its lease is held: open ended every batch
// that no longer runs.
func (b *diskBatch) stored() StoredBatch {
	return StoredBatch{Record: b.record, LeaseHeld: true}
}

// results reads the results in the first size bytes of a batch's file. A line
// that a power cut has damaged is passed over.
func (s *DiskStore) results(id string, size int64) (map[int][]byte, error) {
	f, err := os.Open(s.file(id))
	if err != nil {
		return nil, err
	}
	defer f.Close()
	results := make(map[int][]byte)
	for lines := bufio.NewReader(io.LimitReader(f, size)); ; {
		raw, err := lines.ReadBytes('\n')
		if errors.Is(err, io.EOF) {
			return results, nil
		}
		if err != nil {
			return nil, err
		}
		var line diskLine
		if err := json.Unmarshal(raw, &line); err != nil {
			slog.Warn("a line of a stored batch is damaged", "batch_id", id, "error", err)
			continue
		}
		for i, result := range line.Results {
			results[i] = result
		}
	}
}

func (s *DiskStore) List(_ context.Context, orgID string) ([]StoredBatch, error) {
	return s.list(func(b *diskBatch) bool { return b.orgID == orgID }), nil
}

func (s *DiskStore) ListAll(context.Context) ([]StoredBatch, error) {
	return s.list(func(*diskBatch) bool { return true }), nil
}

func (s *DiskStore) list(keep func(*diskBatch) bool) []StoredBatch {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := time.Now()
	var out []StoredBatch
	for _, b := range s.batches {
		if keep(b) && !b.expired(now) {
			out = append(out, b.stored())
		}
	}
	return out
}

// Expired names the batches that have expired by now, and says of each whether
// it was submitted with an idempotency key.
func (s *DiskStore) Expired(now time.Time) map[string]bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	keyed := make(map[string]bool)
	for id, b := range s.batches {
		if b.expired(now) {
			keyed[id] = b.keyed
		}
	}
	return keyed
}

// Remove deletes a batch. Nobody reads it from then on, also when its file
// cannot be deleted; Sweep tries that again.
func (s *DiskStore) Remove(id string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if b := s.batches[id]; b != nil {
		s.remove(id, b)
	}
}

func (s *DiskStore) remove(id string, b *diskBatch) {
	size := statedir.SizeOnDisk(b.size)
	s.count(b, -size)
	delete(s.batches, id)
	if err := s.unlink(id); err != nil {
		slog.Warn("the file of a stored batch cannot be deleted", "batch_id", id, "error", err)
		s.leave(id, leftover{size: size})
	}
}

// Sweep deletes the files without a batch whose time is over.
func (s *DiskStore) Sweep(now time.Time) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for id, l := range s.leftovers {
		if now.After(l.until) && s.unlink(id) == nil {
			s.take(id)
		}
	}
}

func (s *DiskStore) unlink(id string) error {
	if err := os.Remove(s.file(id)); !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return nil
}

func (s *DiskStore) file(id string) string {
	return filepath.Join(s.share.Path, id+diskBatchSuffix)
}
