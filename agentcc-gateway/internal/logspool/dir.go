package logspool

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"maps"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// notesRecord names the record that holds the spendNotes, next to the batches.
var notesRecord = statedir.Name("tombstones")

// DirStore is the spool in a folder of one gateway, for an install without
// Redis. It keeps, evicts and counts batches as Store does.
type DirStore struct {
	dir     *statedir.Dir
	refused *statedir.Dir // see KeepRefused
	period  string
	now     func() time.Time

	// turn is held by the one that works in the folder and with the fields
	// below (run).
	turn    chan struct{}
	batches []dirBatch // oldest first
	notes   spendNotes
	// evicted are the batches that were dropped with their spend kept, as
	// Waiting named them, and when.
	evicted map[string]time.Time

	leased atomic.Bool // Acquire
}

// dirBatch is a batch's header line in the folder. The batch itself follows.
type dirBatch struct {
	ID string `json:"id"`
	// Seq counts the batches in the order in which they were written, in which
	// they are sent too, also after a restart. That of SpooledAt is another one:
	// a flush makes several at the same time.
	Seq       uint64    `json:"seq"`
	SpooledAt time.Time `json:"spooled_at"`
	Records   int       `json:"records"`
	Attempts  int       `json:"attempts,omitempty"`
	Unsure    bool      `json:"unsure,omitempty"` // Batch.Unsure
	ExpireAt  int64     `json:"expire_at"`
	// Tomb is what the batch's spend becomes when it goes undelivered. It is
	// on the disk only.
	Tomb []tombLine `json:"tomb,omitempty"`
}

// name is what Waiting calls the batch. A part that was delivered changes it.
func (b dirBatch) name() string { return b.ID + "@" + strconv.Itoa(b.Records) }

// spendNotes is the spend of the batches that were evicted.
type spendNotes struct {
	// Spend is by period start, then field.
	Spend map[string]map[string]tomb `json:"spend"`
	// Batches are those that Spend already has, although their record may
	// still be there: a kill or an error came between the two steps.
	Batches []string `json:"batches"`
}

type tomb struct {
	Cost     float64 `json:"c"`
	ExpireMs int64   `json:"e"`
}

// NewDirStore opens the spool in dir, with what an earlier gateway left
// there, for budgets of period. Refused logs go to refused.
func NewDirStore(dir, refused *statedir.Dir, period string) *DirStore {
	if period == "" {
		period = "monthly"
	}
	s := &DirStore{dir: dir, refused: refused, period: period, now: time.Now, turn: make(chan struct{}, 1),
		evicted: map[string]time.Time{}}
	dir.Load(func(name string, header []byte) (owner string, err error) {
		if name == notesRecord {
			_, body, err := dir.Get(name)
			if err != nil {
				return "", err
			}
			return "", json.Unmarshal(body, &s.notes)
		}
		var b dirBatch
		if err := json.Unmarshal(header, &b); err != nil {
			return "", err
		}
		if statedir.Name(b.ID) != name {
			return "", errors.New("the header is not of this batch")
		}
		b.Tomb = nil
		s.batches = append(s.batches, b)
		return "", nil
	})
	if s.notes.Spend == nil {
		s.notes.Spend = map[string]map[string]tomb{}
	}
	slices.SortFunc(s.batches, func(a, b dirBatch) int { return cmp.Compare(a.Seq, b.Seq) })
	for _, id := range slices.Clone(s.notes.Batches) {
		if err := s.evict(id); err != nil {
			slog.Error("log spool: a dropped batch cannot be removed", "error", err)
		}
	}
	// The gateway before may have been sending one when it was killed. The oldest
	// go first, so that is the oldest one that was never sent, or one before it.
	// Of any other, Sending left the mark in the header.
	for i := range s.batches {
		s.batches[i].Unsure = true
		if neverSent(s.batches[i]) {
			break
		}
	}
	return s
}

func neverSent(b dirBatch) bool { return b.Attempts == 0 }

// run does work when it is the caller's turn, and returns when the work is
// done or ctx ends: a disk that does not answer holds nobody up for longer.
// Work that ctx left behind goes on, and keeps the turn until it is done.
func run[T any](ctx context.Context, s *DirStore, work func() (T, error)) (T, error) {
	var none T
	select {
	case s.turn <- struct{}{}:
	case <-ctx.Done():
		return none, fmt.Errorf("the folder of the log spool is busy: %w", ctx.Err())
	}
	type result struct {
		value T
		err   error
	}
	done := make(chan result, 1)
	go func() {
		defer func() { <-s.turn }()
		value, err := work()
		done <- result{value, err}
	}()
	select {
	case r := <-done:
		return r.value, r.err
	case <-ctx.Done():
		return none, fmt.Errorf("the folder of the log spool does not answer: %w", ctx.Err())
	}
}

// encode returns the header of b, but for its place in the order, and the body.
func (s *DirStore) encode(b *Batch) (entry dirBatch, body []byte, err error) {
	m := metaOf(s.period, b)
	entry = dirBatch{ID: b.ID, SpooledAt: b.SpooledAt, Records: len(b.Entries), Attempts: b.Attempts, Unsure: b.Unsure, ExpireAt: m.ExpireAt, Tomb: m.Tomb}
	body, err = json.Marshal(b)
	return entry, body, err
}

// Put spools a sealed batch, in place of one with its id. When the folder has
// no room, the oldest batches go; their spend stays in the notes. A disk
// without room is an error, and no batch goes for it.
func (s *DirStore) Put(ctx context.Context, b *Batch) (Evicted, error) {
	entry, body, err := s.encode(b)
	if err != nil {
		return Evicted{}, err
	}
	return run(ctx, s, func() (gone Evicted, err error) {
		entry.Seq = 1
		if n := len(s.batches); n > 0 {
			entry.Seq = s.batches[n-1].Seq + 1
		}
		header, err := json.Marshal(entry)
		if err != nil {
			return gone, err
		}
		// Before any batch goes for it.
		if statedir.RecordSize(header, body)+s.dir.Size(notesRecord) > s.dir.MaxBytes() {
			return gone, ErrTooLarge
		}
		for {
			err = s.dir.Put(statedir.Name(b.ID), header, body)
			if !errors.Is(err, statedir.ErrFull) {
				break
			}
			i := slices.IndexFunc(s.batches, func(old dirBatch) bool { return old.ID != b.ID })
			if i < 0 {
				return gone, ErrTooLarge
			}
			oldest := s.batches[i]
			spend, unread := s.tombOf(oldest.ID)
			if err := s.evict(oldest.ID); err != nil {
				return gone, err
			}
			gone.Batches++
			gone.Records += oldest.Records
			if unread != nil {
				gone.Unread++
			}
			for _, l := range spend {
				org, _, _ := strings.Cut(l.Field, fieldSep)
				gone.addOrg(org)
			}
		}
		if err != nil {
			return gone, err
		}
		s.forget(b.ID)
		entry.Tomb = nil
		s.batches = append(s.batches, entry)
		return gone, nil
	})
}

// evict takes a batch off the disk and keeps its spend in the notes. The notes
// name the batch, so that a repeat after an error or a kill counts it once.
func (s *DirStore) evict(id string) error {
	var unsaved error
	if !slices.Contains(s.notes.Batches, id) {
		spend, err := s.tombOf(id)
		if err != nil {
			slog.Error("log spool: the spend of a dropped batch cannot be read", "error", err)
		}
		s.bury(spend)
		s.notes.Batches = append(s.notes.Batches, id)
		unsaved = s.saveNotes()
		if unsaved != nil && !errors.Is(unsaved, statedir.ErrFull) && !errors.Is(unsaved, statedir.ErrDiskFull) {
			return unsaved
		}
	}
	if i := slices.IndexFunc(s.batches, func(b dirBatch) bool { return b.ID == id }); i >= 0 {
		maps.DeleteFunc(s.evicted, func(_ string, at time.Time) bool { return s.now().Sub(at) > time.Hour })
		s.evicted[s.batches[i].name()] = s.now()
	}
	if err := s.remove(id); err != nil {
		return err
	}
	s.notes.Batches = slices.DeleteFunc(s.notes.Batches, func(noted string) bool { return noted == id })
	if unsaved != nil {
		// There is room for them now.
		if err := s.saveNotes(); err != nil {
			slog.Error("log spool: the spend of dropped batches is kept in memory only", "error", err)
		}
	}
	return nil
}

func (s *DirStore) tombOf(id string) ([]tombLine, error) {
	header, body, err := s.dir.Open(statedir.Name(id))
	var b dirBatch
	if err == nil {
		body.Close()
		err = json.Unmarshal(header, &b)
	}
	return b.Tomb, err
}

func (s *DirStore) remove(id string) error {
	if err := s.dir.Delete(statedir.Name(id)); err != nil {
		return err
	}
	s.forget(id)
	return nil
}

func (s *DirStore) forget(id string) {
	s.batches = slices.DeleteFunc(s.batches, func(b dirBatch) bool { return b.ID == id })
}

func (s *DirStore) bury(lines []tombLine) {
	now := s.now().UnixMilli()
	for suffix, fields := range s.notes.Spend {
		maps.DeleteFunc(fields, func(_ string, t tomb) bool { return t.ExpireMs <= now })
		if len(fields) == 0 {
			delete(s.notes.Spend, suffix)
		}
	}
	for _, l := range lines {
		if s.notes.Spend[l.Suffix] == nil {
			s.notes.Spend[l.Suffix] = map[string]tomb{}
		}
		t := s.notes.Spend[l.Suffix][l.Field]
		t.Cost += l.Cost
		t.ExpireMs = max(t.ExpireMs, l.ExpireMs)
		s.notes.Spend[l.Suffix][l.Field] = t
	}
}

func (s *DirStore) saveNotes() error {
	body, err := json.Marshal(s.notes)
	if err != nil {
		return err
	}
	return s.dir.Put(notesRecord, []byte("{}"), body)
}

// Oldest returns up to n batches, oldest first. One that the disk does not give
// is passed over: the others do not wait for it.
func (s *DirStore) Oldest(ctx context.Context, n int) ([]Stored, error) {
	return s.first(ctx, n, func(dirBatch) bool { return true })
}

// Unsure names the batches that the webhook may have.
func (s *DirStore) Unsure(ctx context.Context) ([]string, error) {
	return run(ctx, s, func() (ids []string, _ error) {
		for _, b := range s.batches {
			if s.unsure(b) {
				ids = append(ids, b.ID)
			}
		}
		return ids, nil
	})
}

func (s *DirStore) unsure(b dirBatch) bool {
	return b.Unsure && !slices.Contains(s.notes.Batches, b.ID)
}

// Read returns the batches with these ids, but for those that the disk does not
// give.
func (s *DirStore) Read(ctx context.Context, ids []string) ([]Stored, error) {
	return s.first(ctx, len(ids), func(b dirBatch) bool { return slices.Contains(ids, b.ID) })
}

// first reads the first n batches that want accepts.
func (s *DirStore) first(ctx context.Context, n int, want func(dirBatch) bool) ([]Stored, error) {
	return run(ctx, s, func() ([]Stored, error) {
		var out []Stored
		for _, b := range s.batches {
			if len(out) == n || ctx.Err() != nil {
				break
			}
			if !want(b) {
				continue
			}
			if st, err := s.read(b); err != nil {
				slog.Warn("log spool: a batch cannot be read now", "records", b.Records, "error", err)
			} else {
				out = append(out, st)
			}
		}
		return out, nil
	})
}

func (s *DirStore) read(entry dirBatch) (Stored, error) {
	_, body, err := s.dir.Get(statedir.Name(entry.ID))
	if err != nil && !errors.Is(err, fs.ErrNotExist) && !errors.Is(err, statedir.ErrDamaged) {
		return Stored{}, err
	}
	st := Stored{ID: entry.ID, ExpireAt: time.Unix(entry.ExpireAt, 0)}
	var b Batch
	if err := json.Unmarshal(body, &b); err != nil || b.ID != entry.ID {
		st.Corrupt = true
	} else {
		b.Unsure = entry.Unsure
		st.Batch = &b
	}
	return st, nil
}

// Stats reads the spool's size and the age of its oldest batch.
func (s *DirStore) Stats(ctx context.Context) (Stats, error) {
	return run(ctx, s, func() (Stats, error) {
		st := Stats{Pending: int64(len(s.batches))}
		for _, b := range s.batches {
			st.Bytes += s.dir.Size(statedir.Name(b.ID))
		}
		if len(s.batches) > 0 {
			st.Oldest = s.batches[0].SpooledAt
		}
		return st, nil
	})
}

// Period is the budget period the spool counts for.
func (s *DirStore) Period() string { return s.period }

// Waiting names the batches that wait to be delivered.
func (s *DirStore) Waiting(ctx context.Context) ([]string, error) {
	return run(ctx, s, func() ([]string, error) {
		names := make([]string, len(s.batches))
		for i, b := range s.batches {
			names[i] = b.name()
		}
		return names, nil
	})
}

// Snapshot is the spend of the undelivered batches and of the evicted ones. A
// batch that cannot be read or is not sealed with one of keys has none, but it
// waits like the others (Waiting).
func (s *DirStore) Snapshot(ctx context.Context, last *Raw, keys ...[]byte) (*Raw, error) {
	var batches map[string]dirBatch // of the last look, by name
	look := func(ctx context.Context) (*Raw, error) {
		return run(ctx, s, func() (*Raw, error) {
			r := s.look()
			batches = make(map[string]dirBatch, len(s.batches))
			for _, b := range s.batches {
				batches[b.name()] = b
			}
			return r, nil
		})
	}
	// Not in the turn: a flush that spools must not wait for all of it.
	return snapshot(ctx, last, look, func(ctx context.Context, names []string) (map[string][]SpendLine, error) {
		lines := map[string][]SpendLine{}
		for _, name := range names {
			if err := ctx.Err(); err != nil {
				return nil, err
			}
			st, err := s.read(batches[name])
			if err != nil {
				slog.Warn("log spool: a batch cannot be read, and its spend does not count", "records", batches[name].Records, "error", err)
			}
			lines[name] = countedSpend(st.Batch, keys)
		}
		return lines, nil
	})
}

// look is what the folder holds now. The spend of a batch that is noted already is
// in Tombs, so the batch counts as dropped although it is still there.
func (s *DirStore) look() *Raw {
	r := &Raw{unsure: map[string]bool{}, Tombs: map[string]float64{}, TombStart: PeriodStart(s.period, s.now()), dropped: slices.Collect(maps.Keys(s.evicted))}
	suffix := "total"
	if s.period != "total" {
		suffix = strconv.FormatInt(r.TombStart.Unix(), 10)
	}
	for field, t := range s.notes.Spend[suffix] {
		r.Tombs[field] = t.Cost
	}
	for _, b := range s.batches {
		if slices.Contains(s.notes.Batches, b.ID) {
			r.dropped = append(r.dropped, b.name())
		} else {
			r.waiting = append(r.waiting, b.name())
			if b.Unsure {
				r.unsure[b.name()] = true
			}
		}
	}
	return r
}

// KeepRefused stores the entries for the operator. Nothing reads them again.
func (s *DirStore) KeepRefused(ctx context.Context, entries []json.RawMessage) (string, error) {
	body, err := json.Marshal(entries)
	if err != nil {
		return "", err
	}
	header, err := json.Marshal(map[string]any{"refused_at": s.now().UTC(), "records": len(entries)})
	if err != nil {
		return "", err
	}
	return run(ctx, s, func() (string, error) {
		return s.refused.Path(), s.refused.Put(statedir.Name(string(body)), header, body)
	})
}

// Acquire gives the lease to one at a time. It has no end of its own: a folder has
// one gateway, and the lease ends with it.
func (s *DirStore) Acquire(context.Context) (Lease, error) {
	if s.leased.Swap(true) {
		return nil, nil
	}
	return &dirLease{store: s}, nil
}

type dirLease struct {
	store   *DirStore
	release sync.Once
}

func (l *dirLease) Renew(context.Context) bool { return true }
func (l *dirLease) Release(context.Context) {
	l.release.Do(func() { l.store.leased.Store(false) })
}

func (l *dirLease) do(ctx context.Context, work func(s *DirStore) error) error {
	_, err := run(ctx, l.store, func() (struct{}, error) { return struct{}{}, work(l.store) })
	return err
}

// Sending marks the batch in memory: after a kill, NewDirStore finds it. It would
// not when an older one is passed over (first), so the mark goes to the disk then.
func (l *dirLease) Sending(ctx context.Context, id string) error {
	return l.do(ctx, func(s *DirStore) error {
		i := slices.IndexFunc(s.batches, func(b dirBatch) bool { return b.ID == id })
		if i < 0 || s.batches[i].Unsure {
			return nil
		}
		s.batches[i].Unsure = true
		if slices.ContainsFunc(s.batches[:i], neverSent) {
			if err := s.markUnsure(id); err != nil {
				slog.Warn("log spool: the disk does not take the mark of a batch that is being sent; when the gateway is killed now, its spend can count twice", "error", err)
			}
		}
		return nil
	})
}

// markUnsure sets Unsure in the batch's header on the disk.
func (s *DirStore) markUnsure(id string) error {
	header, body, err := s.dir.Get(statedir.Name(id))
	if err != nil {
		return err
	}
	var b dirBatch
	if err := json.Unmarshal(header, &b); err != nil {
		return err
	}
	b.Unsure = true
	if header, err = json.Marshal(b); err != nil {
		return err
	}
	return s.dir.Put(statedir.Name(id), header, body)
}

// Delivered removes a batch that the webhook took.
func (l *dirLease) Delivered(ctx context.Context, id string) error {
	return l.do(ctx, func(s *DirStore) error { return s.remove(id) })
}

// Remove removes a batch without its spend.
func (l *dirLease) Remove(ctx context.Context, id string) error {
	return l.do(ctx, func(s *DirStore) error { return s.remove(id) })
}

// Drop is Remove: a batch whose MAC failed is never counted.
func (l *dirLease) Drop(ctx context.Context, id string) error { return l.Remove(ctx, id) }

// Evict removes a batch that has to go undelivered and keeps its spend.
func (l *dirLease) Evict(ctx context.Context, id string) error {
	return l.do(ctx, func(s *DirStore) error { return s.evict(id) })
}

// Update rewrites a batch: its attempts, or what is left of it, resealed.
func (l *dirLease) Update(ctx context.Context, b *Batch) error {
	entry, body, err := l.store.encode(b)
	if err != nil {
		return err
	}
	return l.do(ctx, func(s *DirStore) error {
		i := slices.IndexFunc(s.batches, func(old dirBatch) bool { return old.ID == b.ID })
		if i < 0 {
			return nil
		}
		entry.Seq = s.batches[i].Seq
		header, err := json.Marshal(entry)
		if err != nil {
			return err
		}
		if err := s.dir.Put(statedir.Name(b.ID), header, body); err != nil {
			return err
		}
		entry.Tomb = nil
		s.batches[i] = entry
		return nil
	})
}
