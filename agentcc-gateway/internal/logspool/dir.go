package logspool

import (
	"context"
	"encoding/json"
	"errors"
	"io/fs"
	"log/slog"
	"sort"
	"strconv"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// tombRecord names the record that holds the tombstones, next to the batches.
var tombRecord = statedir.Name("tombstones")

// DirStore is the spool in a folder of one gateway, for an install without
// Redis. It keeps, evicts and counts batches as Store does.
type DirStore struct {
	dir    *statedir.Dir
	period string
	now    func() time.Time

	mu      sync.Mutex
	batches []dirBatch // oldest first
	// tombs is the spend of evicted batches: period start, then field.
	tombs map[string]map[string]tomb
}

// dirBatch is a batch's header line in the folder. The batch itself follows.
type dirBatch struct {
	ID        string    `json:"id"`
	SpooledAt time.Time `json:"spooled_at"`
	Records   int       `json:"records"`
	ExpireAt  int64     `json:"expire_at"`
	// Tomb is what the batch's spend becomes when it goes undelivered. It is
	// on the disk only.
	Tomb []tombLine `json:"tomb,omitempty"`
}

type tomb struct {
	Cost     float64 `json:"c"`
	ExpireMs int64   `json:"e"`
}

// NewDirStore opens the spool in dir, with what an earlier gateway left
// there, for budgets of period.
func NewDirStore(dir *statedir.Dir, period string) *DirStore {
	if period == "" {
		period = "monthly"
	}
	s := &DirStore{dir: dir, period: period, now: time.Now, tombs: map[string]map[string]tomb{}}
	dir.Load(func(name string, header []byte) bool {
		if name == tombRecord {
			_, body, err := dir.Get(name)
			if err == nil {
				err = json.Unmarshal(body, &s.tombs)
			}
			if err != nil {
				slog.Error("log spool: the spend of dropped batches cannot be read", "error", err)
			}
			return true
		}
		var b dirBatch
		if json.Unmarshal(header, &b) == nil && b.ID != "" {
			b.Tomb = nil
			s.batches = append(s.batches, b)
		}
		return true
	})
	sort.Slice(s.batches, func(i, j int) bool { return s.batches[i].SpooledAt.Before(s.batches[j].SpooledAt) })
	return s
}

// Put spools a sealed batch. When there is no room, the oldest batches go;
// their spend stays as tombstones.
func (s *DirStore) Put(_ context.Context, b *Batch) (evictedBatches, evictedRecords int, err error) {
	m := metaOf(s.period, b)
	entry := dirBatch{ID: b.ID, SpooledAt: b.SpooledAt, Records: len(b.Entries), ExpireAt: m.ExpireAt, Tomb: m.Tomb}
	header, err := json.Marshal(entry)
	if err != nil {
		return 0, 0, err
	}
	body, err := json.Marshal(b)
	if err != nil {
		return 0, 0, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	for {
		err = s.dir.Put(statedir.Name(b.ID), header, body)
		if !errors.Is(err, statedir.ErrFull) {
			break
		}
		if len(s.batches) == 0 {
			return evictedBatches, evictedRecords, ErrTooLarge
		}
		oldest := s.batches[0]
		if err := s.remove(oldest.ID, true); err != nil {
			return evictedBatches, evictedRecords, err
		}
		evictedBatches++
		evictedRecords += oldest.Records
	}
	if err != nil {
		return evictedBatches, evictedRecords, err
	}
	entry.Tomb = nil
	s.batches = append(s.batches, entry)
	return evictedBatches, evictedRecords, nil
}

// remove takes a batch off the disk. With keepSpend its spend moves to the
// tombstones first, so that a kill in between counts it twice, not never.
func (s *DirStore) remove(id string, keepSpend bool) error {
	i := s.index(id)
	if i < 0 {
		return nil
	}
	var unsaved error
	if keepSpend {
		header, _, err := s.dir.Get(statedir.Name(id))
		var b dirBatch
		if err == nil {
			err = json.Unmarshal(header, &b)
		}
		if err != nil {
			slog.Error("log spool: the spend of a dropped batch cannot be read", "error", err)
		}
		s.bury(b.Tomb)
		unsaved = s.saveTombs()
	}
	if err := s.dir.Delete(statedir.Name(id)); err != nil {
		return err
	}
	s.batches = append(s.batches[:i], s.batches[i+1:]...)
	if unsaved != nil {
		// A full folder has room for them now.
		if err := s.saveTombs(); err != nil {
			slog.Error("log spool: the spend of dropped batches is kept in memory only", "error", err)
		}
	}
	return nil
}

func (s *DirStore) index(id string) int {
	for i := range s.batches {
		if s.batches[i].ID == id {
			return i
		}
	}
	return -1
}

func (s *DirStore) bury(lines []tombLine) {
	now := s.now().UnixMilli()
	for suffix, fields := range s.tombs {
		for field, t := range fields {
			if t.ExpireMs <= now {
				delete(fields, field)
			}
		}
		if len(fields) == 0 {
			delete(s.tombs, suffix)
		}
	}
	for _, l := range lines {
		if s.tombs[l.Suffix] == nil {
			s.tombs[l.Suffix] = map[string]tomb{}
		}
		t := s.tombs[l.Suffix][l.Field]
		t.Cost += l.Cost
		t.ExpireMs = max(t.ExpireMs, l.ExpireMs)
		s.tombs[l.Suffix][l.Field] = t
	}
}

func (s *DirStore) saveTombs() error {
	body, err := json.Marshal(s.tombs)
	if err != nil {
		return err
	}
	return s.dir.Put(tombRecord, []byte("{}"), body)
}

// Oldest returns up to n batches, oldest first.
func (s *DirStore) Oldest(_ context.Context, n int) ([]Stored, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	oldest := s.batches[:min(n, len(s.batches))]
	out := make([]Stored, 0, len(oldest))
	for _, b := range oldest {
		st, err := s.read(b)
		if err != nil {
			return nil, err
		}
		out = append(out, st)
	}
	return out, nil
}

func (s *DirStore) read(entry dirBatch) (Stored, error) {
	_, body, err := s.dir.Get(statedir.Name(entry.ID))
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return Stored{}, err
	}
	st := Stored{ID: entry.ID, ExpireAt: time.Unix(entry.ExpireAt, 0)}
	var b Batch
	if err := json.Unmarshal(body, &b); err != nil || b.ID != entry.ID {
		st.Corrupt = true
	} else {
		st.Batch = &b
	}
	return st, nil
}

// Stats reads the spool's size and the age of its oldest batch.
func (s *DirStore) Stats(context.Context) (Stats, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	st := Stats{Pending: int64(len(s.batches))}
	for _, b := range s.batches {
		st.Bytes += s.dir.Size(statedir.Name(b.ID))
	}
	if len(s.batches) > 0 {
		st.Oldest = s.batches[0].SpooledAt
	}
	return st, nil
}

// Snapshot is the spend of the undelivered batches and of the evicted ones.
func (s *DirStore) Snapshot(_ context.Context, keys ...[]byte) (*Raw, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	start := PeriodStart(s.period, s.now())
	suffix := "total"
	if s.period != "total" {
		suffix = strconv.FormatInt(start.Unix(), 10)
	}
	tombs := map[string]float64{}
	for field, t := range s.tombs[suffix] {
		tombs[field] = t.Cost
	}
	c := rawCount{raw: &Raw{Tombs: tombs, TombStart: start}, seen: map[seenKey]bool{}, keys: keys}
	for _, b := range s.batches { // one at a time: together they can be large
		st, err := s.read(b)
		if err != nil {
			return nil, err
		}
		c.add(st)
	}
	return c.raw, nil
}

// Acquire always gives the lease: a folder has one gateway, and a gateway
// drains from one goroutine.
func (s *DirStore) Acquire(context.Context) (Lease, error) {
	return dirLease{s}, nil
}

type dirLease struct{ store *DirStore }

func (l dirLease) Renew(context.Context) bool { return true }
func (l dirLease) Release(context.Context)    {}

func (l dirLease) remove(id string, keepSpend bool) error {
	l.store.mu.Lock()
	defer l.store.mu.Unlock()
	return l.store.remove(id, keepSpend)
}

func (l dirLease) Delivered(_ context.Context, id string) error { return l.remove(id, false) }
func (l dirLease) Remove(_ context.Context, id string) error    { return l.remove(id, false) }
func (l dirLease) Drop(_ context.Context, id string) error      { return l.remove(id, false) }
func (l dirLease) Evict(_ context.Context, id string) error     { return l.remove(id, true) }

// Update rewrites a batch (its attempts, resealed).
func (l dirLease) Update(_ context.Context, b *Batch) error {
	s := l.store
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.index(b.ID) < 0 {
		return nil
	}
	header, _, err := s.dir.Get(statedir.Name(b.ID))
	if err != nil {
		return err
	}
	body, err := json.Marshal(b)
	if err != nil {
		return err
	}
	return s.dir.Put(statedir.Name(b.ID), header, body)
}
