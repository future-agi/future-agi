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
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

const (
	journalSuffix = ".log"
	// journalAsideSuffix is added to a part that cannot be read.
	journalAsideSuffix = ".unreadable"
	// journalPartBytes is the size at which a part ends and the next begins.
	journalPartBytes = 4 << 20
	// journalQueueBytes bounds the entries that wait for a slow disk.
	journalQueueBytes = 16 << 20
)

// journalWait is how long Add waits for its entry to be in the folder. A disk
// that is slower than this does not hold the calls up.
const journalWait = 100 * time.Millisecond

// Journal is the copy on disk of the request logs that wait in memory for the
// next send. A gateway that is killed leaves it behind, and the next one
// spools what it holds. The logs a part holds are removed with it, once all
// of them have left the memory.
type Journal struct {
	share statedir.Share
	left  []string // the parts of an earlier gateway

	mu     sync.Mutex
	queue  []journalOp
	queued int64         // bytes of the entries in queue
	idle   chan struct{} // closed when the queue is worked off, nil while it is
	slow   bool          // an Add gave up waiting since the queue was empty
	lossy  bool          // the last entry has no copy, and that was logged
	missed int64         // Missed

	// The rest is only used by the goroutine that works the queue off.
	last   *journalPart
	next   int64
	bytes  int64
	holder map[string]*journalPart // by request id
}

type journalPart struct {
	file  *os.File
	bytes int64
	ids   map[string]struct{}
}

// journalOp is an entry to write, or the ids of entries that are done.
type journalOp struct {
	id      string
	line    []byte
	written chan struct{} // closed when the entry was written, or could not be
	done    []string
}

// journalLine is an entry, or the ids of entries that need no copy any more.
type journalLine struct {
	ID    string          `json:"id,omitempty"`
	Entry json.RawMessage `json:"entry,omitempty"`
	Done  []string        `json:"done,omitempty"`
}

// OpenJournal opens the journal in share. Call Recover next.
func OpenJournal(share statedir.Share) (*Journal, error) {
	if err := os.MkdirAll(share.Path, 0o700); err != nil {
		return nil, fmt.Errorf("create the log journal: %w", err)
	}
	entries, err := os.ReadDir(share.Path)
	if err != nil {
		return nil, fmt.Errorf("read the log journal: %w", err)
	}
	j := &Journal{share: share, holder: map[string]*journalPart{}}
	for _, e := range entries { // in the order of their names, which is that of time
		if info, err := e.Info(); err == nil {
			j.bytes += info.Size()
		}
		if strings.HasSuffix(e.Name(), journalSuffix) {
			j.left = append(j.left, filepath.Join(share.Path, e.Name()))
		}
	}
	return j, nil
}

// Recovered is what Recover did.
type Recovered struct {
	Logs int // moved to the spool
	// The oldest batches that the spool dropped to make room, and their logs.
	DroppedBatches, DroppedLogs int
}

// Recover moves the logs that an earlier gateway left in memory to spool,
// sealed with key. A part stays until the spool has it.
func (j *Journal) Recover(ctx context.Context, spool Spool, key []byte) (Recovered, error) {
	var recovered Recovered
	for len(j.left) > 0 {
		part := j.left[0]
		entries, unreadable := readJournalPart(part)
		for _, chunk := range Split(entries) {
			if err := recovered.add(ctx, spool, key, part, chunk); err != nil {
				return recovered, err
			}
		}
		if unreadable != nil {
			aside := part + journalAsideSuffix
			slog.Warn("log journal: a part of it cannot be read and was set aside", "file", aside, "recovered", len(entries), "error", unreadable)
			if err := os.Rename(part, aside); err != nil {
				slog.Warn("log journal: the part cannot be set aside and is read again at the next start", "error", err)
			}
		} else {
			info, err := os.Stat(part)
			if err == nil {
				err = os.Remove(part)
			}
			if err != nil {
				return recovered, err
			}
			j.bytes -= info.Size()
		}
		j.left = j.left[1:]
	}
	return recovered, nil
}

// add spools entries of a part and then marks them done in it. After a kill
// between the two, the same batch comes again and replaces itself: its id is
// made of the entries' ids. The killed gateway may have been sending them.
func (r *Recovered) add(ctx context.Context, spool Spool, key []byte, part string, entries []json.RawMessage) error {
	batch, _, err := NewBatch(key, time.Now(), entries, nil)
	if err != nil {
		return err
	}
	batch.Unsure = true
	ids := make([]string, 0, len(batch.Entries))
	for _, e := range batch.Entries {
		if id := journalID(e); id != "" {
			ids = append(ids, id)
		}
	}
	if len(ids) == 0 {
		return nil
	}
	batch.ID = statedir.Name(append([]string{filepath.Base(part)}, ids...)...)
	batch.Seal(key)
	evicted, err := spool.Put(ctx, batch)
	r.DroppedBatches += evicted.Batches
	r.DroppedLogs += evicted.Records
	if err != nil {
		return err
	}
	r.Logs += len(ids)
	raw, err := json.Marshal(journalLine{Done: ids})
	if err != nil {
		return err
	}
	f, err := os.OpenFile(part, os.O_WRONLY|os.O_APPEND, 0)
	if err != nil {
		return err
	}
	defer f.Close()
	// On a line of its own: the last one may have been cut off by the kill.
	_, err = f.Write(slices.Concat([]byte{'\n'}, raw, []byte{'\n'}))
	return err
}

// journalID is the id that the log sender adds an entry under. A request and its late
// cost have one request id, and a copy each.
func journalID(entry json.RawMessage) string {
	var e struct {
		RequestID      string `json:"request_id"`
		SettlesRequest bool   `json:"settles_request"`
	}
	if json.Unmarshal(entry, &e) == nil && e.RequestID != "" && e.SettlesRequest {
		return e.RequestID + "/settles"
	}
	return e.RequestID
}

// readJournalPart returns what waits in a part, also when the error says that
// some of the part cannot be read.
func readJournalPart(path string) (waiting []json.RawMessage, unreadable error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	var order []string
	entries := map[string]json.RawMessage{}
	damaged := 0
	for r := bufio.NewReader(f); ; {
		raw, err := r.ReadBytes('\n')
		if err != nil {
			if !errors.Is(err, io.EOF) {
				unreadable = err
			}
			break // a last line without its end was cut off by the kill
		}
		if len(raw) == 1 {
			continue
		}
		var line journalLine
		if json.Unmarshal(raw, &line) != nil {
			damaged++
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
	if damaged > 1 && unreadable == nil { // one can be a line that a kill cut off
		unreadable = fmt.Errorf("%d damaged lines", damaged)
	}
	for _, id := range order {
		if entry, ok := entries[id]; ok {
			waiting = append(waiting, entry)
			delete(entries, id)
		}
	}
	return waiting, unreadable
}

// Add keeps a copy of a log entry until Done. It is written, not synced: it
// survives a killed gateway, not a power cut. It returns after journalWait
// even when the disk does not answer.
func (j *Journal) Add(id string, entry json.RawMessage) {
	if j == nil || id == "" {
		return
	}
	line, err := json.Marshal(journalLine{ID: id, Entry: entry})
	if err != nil {
		return
	}
	line = append(line, '\n')
	op := journalOp{id: id, line: line, written: make(chan struct{})}
	j.mu.Lock()
	if j.queued+int64(len(line)) > journalQueueBytes {
		j.lose(1, errors.New("the disk is too slow"))
		j.mu.Unlock()
		return
	}
	j.queued += int64(len(line))
	j.put(op)
	slow := j.slow
	if slow {
		j.missed++
	}
	j.mu.Unlock()
	if slow {
		return // one call waited in vain already
	}
	timer := time.NewTimer(journalWait)
	defer timer.Stop()
	select {
	case <-op.written:
	case <-timer.C:
		j.mu.Lock()
		j.slow = j.idle != nil
		j.missed++
		j.mu.Unlock()
	}
}

// Missed counts the entries that had no copy yet when Add returned, or never got
// one: the folder is full, or the disk fails or is slow.
func (j *Journal) Missed() int64 {
	if j == nil {
		return 0
	}
	j.mu.Lock()
	defer j.mu.Unlock()
	return j.missed
}

// Done drops the copies of entries that were delivered, spooled or dropped. It
// does not wait for the disk.
func (j *Journal) Done(ids []string) {
	if j == nil || len(ids) == 0 {
		return
	}
	j.mu.Lock()
	defer j.mu.Unlock()
	j.put(journalOp{done: ids})
}

// Flush waits until everything before it is in the folder, or ctx ends.
func (j *Journal) Flush(ctx context.Context) {
	if j == nil {
		return
	}
	j.mu.Lock()
	idle := j.idle
	j.mu.Unlock()
	if idle == nil {
		return
	}
	select {
	case <-idle:
	case <-ctx.Done():
	}
}

// put hands op to the goroutine that writes, which lives while there is work.
// The caller holds mu.
func (j *Journal) put(op journalOp) {
	j.queue = append(j.queue, op)
	if j.idle == nil {
		j.idle = make(chan struct{})
		go j.work()
	}
}

func (j *Journal) work() {
	for {
		j.mu.Lock()
		ops := j.queue
		j.queue, j.queued = nil, 0
		if len(ops) == 0 {
			close(j.idle)
			j.idle, j.slow = nil, false
			j.mu.Unlock()
			return
		}
		j.mu.Unlock()
		for len(ops) > 0 {
			if ops[0].written == nil {
				j.finish(ops[0].done)
				ops = ops[1:]
				continue
			}
			n := slices.IndexFunc(ops, func(op journalOp) bool { return op.written == nil })
			if n < 0 {
				n = len(ops)
			}
			j.write(ops[:n])
			ops = ops[n:]
		}
	}
}

// write appends entries to the last part, all in one write.
func (j *Journal) write(adds []journalOp) {
	var lines []byte
	for _, op := range adds {
		defer close(op.written)
		lines = append(lines, op.line...)
	}
	err := j.append(lines)
	j.mu.Lock()
	if err != nil {
		j.lose(len(adds), err)
	} else {
		j.lossy = false
	}
	j.mu.Unlock()
	if err != nil {
		return
	}
	part := j.last
	for _, op := range adds {
		if earlier := j.holder[op.id]; earlier != nil && earlier != part {
			j.release(op.id)
			if len(earlier.ids) == 0 {
				j.end(earlier)
			}
		}
		part.ids[op.id] = struct{}{}
		j.holder[op.id] = part
	}
}

func (j *Journal) append(lines []byte) error {
	if j.bytes+int64(len(lines)) > j.share.MaxBytes {
		return errors.New("it is full")
	}
	if j.last == nil || j.last.bytes >= journalPartBytes {
		if err := j.begin(); err != nil {
			return err
		}
	}
	part := j.last
	err := j.writeTo(part, lines)
	if err != nil && len(part.ids) == 0 {
		j.end(part)
	}
	return err
}

func (j *Journal) writeTo(part *journalPart, lines []byte) error {
	n, err := part.file.Write(lines)
	if err != nil {
		// No line must follow half of another one.
		if part.file.Truncate(part.bytes) == nil {
			n = 0
		} else if part == j.last {
			j.last = nil
		}
	}
	part.bytes += int64(n)
	j.bytes += int64(n)
	return err
}

// finish marks ids as done in their parts, and removes the parts that hold
// nothing else.
func (j *Journal) finish(ids []string) {
	byPart := map[*journalPart][]string{}
	for _, id := range ids {
		if part := j.holder[id]; part != nil {
			byPart[part] = append(byPart[part], id)
			j.release(id)
		}
	}
	for part, ids := range byPart {
		if len(part.ids) == 0 {
			j.end(part)
			continue
		}
		if raw, err := json.Marshal(journalLine{Done: ids}); err == nil {
			_ = j.writeTo(part, append(raw, '\n')) // without it these are sent once more after a kill
		}
	}
}

func (j *Journal) release(id string) {
	delete(j.holder[id].ids, id)
	delete(j.holder, id)
}

func (j *Journal) begin() error {
	// Named by the time, so that no two parts ever had the same name.
	j.next = max(j.next+1, time.Now().UnixNano())
	name := fmt.Sprintf("%020d%s", j.next, journalSuffix)
	f, err := os.OpenFile(filepath.Join(j.share.Path, name), os.O_CREATE|os.O_EXCL|os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		return err
	}
	j.last = &journalPart{file: f, ids: map[string]struct{}{}}
	return nil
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

// lose counts n logs without a copy, and says so once until a write works again.
// The caller holds mu.
func (j *Journal) lose(n int, err error) {
	j.missed += int64(n)
	if !j.lossy {
		slog.Warn("log journal: request logs that wait for the next send are in memory only; a killed gateway loses them", "error", err)
	}
	j.lossy = true
}
