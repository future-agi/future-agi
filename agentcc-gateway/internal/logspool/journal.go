package logspool

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	journalSuffix = ".log"
	// journalPartBytes is the size at which a part ends and the next begins.
	journalPartBytes = 4 << 20
	// recoverBatch is how many log entries one recovered batch holds.
	recoverBatch = 500
)

// Journal is the copy on disk of the request logs that wait in memory for the
// next send. A gateway that is killed leaves it behind, and the next one
// spools what it holds. The logs a part holds are removed with it, once all
// of them have left the memory.
type Journal struct {
	path     string
	maxBytes int64
	left     []string // the parts of an earlier gateway

	mu     sync.Mutex
	last   *journalPart
	next   int64
	bytes  int64
	holder map[string]*journalPart // by request id
	broken bool
}

type journalPart struct {
	file  *os.File
	bytes int64
	ids   map[string]struct{}
}

// journalLine is an entry, or the ids of entries that need no copy any more.
type journalLine struct {
	ID    string          `json:"id,omitempty"`
	Entry json.RawMessage `json:"entry,omitempty"`
	Done  []string        `json:"done,omitempty"`
}

// OpenJournal opens the journal in the folder path. Call Recover next.
func OpenJournal(path string, maxBytes int64) (*Journal, error) {
	if err := os.MkdirAll(path, 0o700); err != nil {
		return nil, fmt.Errorf("create the log journal: %w", err)
	}
	entries, err := os.ReadDir(path)
	if err != nil {
		return nil, fmt.Errorf("read the log journal: %w", err)
	}
	j := &Journal{path: path, maxBytes: maxBytes, holder: map[string]*journalPart{}}
	for _, e := range entries { // in the order of their numbers
		number, ok := strings.CutSuffix(e.Name(), journalSuffix)
		if !ok {
			continue
		}
		n, err := strconv.ParseInt(number, 10, 64)
		if err != nil {
			continue
		}
		j.left = append(j.left, filepath.Join(path, e.Name()))
		j.next = max(j.next, n+1)
	}
	return j, nil
}

// Recover moves the logs that an earlier gateway left in memory to spool,
// sealed with key, and returns how many. A part stays until the spool has it.
func (j *Journal) Recover(ctx context.Context, spool Spool, key []byte) (int, error) {
	recovered := 0
	for len(j.left) > 0 {
		entries, err := readJournalPart(j.left[0])
		if err != nil {
			return recovered, err
		}
		for start := 0; start < len(entries); start += recoverBatch {
			if err := ctx.Err(); err != nil {
				return recovered, err
			}
			batch, _, err := NewBatch(key, time.Now(), entries[start:min(start+recoverBatch, len(entries))], nil)
			if err != nil {
				return recovered, err
			}
			if _, _, err := spool.Put(ctx, batch); err != nil {
				return recovered, err
			}
			recovered += len(batch.Entries)
		}
		if err := os.Remove(j.left[0]); err != nil {
			return recovered, err
		}
		j.left = j.left[1:]
	}
	return recovered, nil
}

func readJournalPart(path string) ([]json.RawMessage, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	var order []string
	entries := map[string]json.RawMessage{}
	r := bufio.NewReader(f)
	for {
		raw, err := r.ReadBytes('\n')
		if errors.Is(err, io.EOF) {
			break // a last line without its end was cut off by the kill
		}
		if err != nil {
			return nil, err
		}
		var line journalLine
		if json.Unmarshal(raw, &line) != nil {
			continue
		}
		if line.ID != "" {
			order = append(order, line.ID)
			entries[line.ID] = line.Entry
		}
		for _, id := range line.Done {
			delete(entries, id)
		}
	}
	out := make([]json.RawMessage, 0, len(entries))
	for _, id := range order {
		if entry, ok := entries[id]; ok {
			out = append(out, entry)
			delete(entries, id)
		}
	}
	return out, nil
}

// Add keeps a copy of a log entry until Done. It is written, not synced: it
// survives a killed gateway, not a power cut.
func (j *Journal) Add(id string, entry json.RawMessage) {
	if j == nil || id == "" {
		return
	}
	raw, err := json.Marshal(journalLine{ID: id, Entry: entry})
	if err != nil {
		return
	}
	j.mu.Lock()
	defer j.mu.Unlock()
	if j.bytes+int64(len(raw)) > j.maxBytes {
		j.fail(errors.New("it is full"))
		return
	}
	if j.last == nil || j.last.bytes >= journalPartBytes {
		if err := j.begin(); err != nil {
			j.fail(err)
			return
		}
	}
	part := j.last
	if err := j.write(part, raw); err != nil {
		j.fail(err)
		j.last = nil // the next line must not follow half of this one
		if len(part.ids) == 0 {
			j.end(part)
		}
		return
	}
	j.broken = false
	if earlier := j.holder[id]; earlier != nil && earlier != part {
		j.done(id)
		if len(earlier.ids) == 0 {
			j.end(earlier)
		}
	}
	part.ids[id] = struct{}{}
	j.holder[id] = part
}

// Done drops the copies of entries that were delivered, spooled or dropped.
func (j *Journal) Done(ids []string) {
	if j == nil {
		return
	}
	j.mu.Lock()
	defer j.mu.Unlock()
	byPart := map[*journalPart][]string{}
	for _, id := range ids {
		if part := j.holder[id]; part != nil {
			byPart[part] = append(byPart[part], id)
			j.done(id)
		}
	}
	for part, ids := range byPart {
		if len(part.ids) == 0 {
			j.end(part)
			continue
		}
		if raw, err := json.Marshal(journalLine{Done: ids}); err == nil {
			_ = j.write(part, raw) // without it these are sent once more
		}
	}
}

func (j *Journal) done(id string) {
	if part := j.holder[id]; part != nil {
		delete(part.ids, id)
		delete(j.holder, id)
	}
}

func (j *Journal) begin() error {
	name := fmt.Sprintf("%020d%s", j.next, journalSuffix)
	f, err := os.OpenFile(filepath.Join(j.path, name), os.O_CREATE|os.O_EXCL|os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		return err
	}
	j.next++
	j.last = &journalPart{file: f, ids: map[string]struct{}{}}
	return nil
}

func (j *Journal) write(part *journalPart, raw []byte) error {
	n, err := part.file.Write(append(raw, '\n'))
	part.bytes += int64(n)
	j.bytes += int64(n)
	return err
}

func (j *Journal) end(part *journalPart) {
	if part == j.last {
		j.last = nil
	}
	j.bytes -= part.bytes
	part.file.Close()
	if err := os.Remove(part.file.Name()); err != nil {
		slog.Warn("log journal: a finished part cannot be removed; its logs are sent once more after a restart", "error", err)
	}
}

// fail says once, until a write works again, that logs have no copy.
func (j *Journal) fail(err error) {
	if !j.broken {
		slog.Warn("log journal: request logs that wait for the next send are in memory only; a killed gateway loses them", "error", err)
	}
	j.broken = true
}
