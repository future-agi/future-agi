package batch

import (
	"context"
	"encoding/json"
	"sort"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// repMemStore is a ReplicatedStore held in memory. Two Processors given the same
// repMemStore behave like two replicas given the same Redis: it follows the
// RedisStore's rules (lease with fence, first result wins, started marks).
type repMemStore struct {
	mu      sync.Mutex
	batches map[string]*memBatch
}

type memBatch struct {
	meta        Meta
	requests    []*models.ChatCompletionRequest
	hasRequests bool
	results     map[int]*Result
	started     map[int]int64
	fence       int64
	leaseOwner  string
	leaseFence  int64
	leaseExpiry time.Time
	registered  bool // listed for the reaper (Register)
	accepted    bool // confirmed to the submitter (Confirm); until then never claimed
}

func newRepMemStore() *repMemStore { return &repMemStore{batches: map[string]*memBatch{}} }

func (b *memBatch) leaseLive() bool { return b.leaseOwner != "" && time.Now().Before(b.leaseExpiry) }

func (b *memBatch) holds(l Lease) bool {
	return b.leaseLive() && b.leaseOwner == l.Owner && b.leaseFence == l.Fence
}

func (s *repMemStore) Create(_ context.Context, m Meta, requests []*models.ChatCompletionRequest, _ time.Duration) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	// As createScript: an existing id is refused unless its batch ended without
	// ever being accepted and has the same request hash. (Nothing expires here.)
	if b, ok := s.batches[m.ID]; ok {
		if b.accepted || b.meta.CompletedAt == nil || b.meta.RequestHash != m.RequestHash {
			return ErrBatchExists
		}
	}
	s.batches[m.ID] = &memBatch{meta: m, requests: requests, hasRequests: true, results: map[int]*Result{}, started: map[int]int64{}}
	return nil
}

func (s *repMemStore) Register(_ context.Context, id string, _ time.Duration) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if b, err := s.get(id); err == nil {
		b.registered = true
	}
	return nil
}

func (s *repMemStore) Confirm(_ context.Context, id string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	b, err := s.get(id)
	// As confirmScript: a repeated confirm of an accepted batch succeeds, also
	// once the batch has ended.
	if err != nil || (!b.accepted && b.meta.CompletedAt != nil) {
		return ErrNotFound
	}
	b.accepted = true
	return nil
}

func (s *repMemStore) Discard(_ context.Context, id string, at time.Time, _ time.Duration) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	b, err := s.get(id)
	if err != nil {
		return ErrNotFound
	}
	// As discardScript: a batch that was accepted, has a lease or a started item,
	// or has ended is left as it is (and stays listed).
	if b.accepted || b.meta.CompletedAt != nil || b.leaseLive() || len(b.started) > 0 {
		return ErrNotDiscarded
	}
	b.meta.Status, b.meta.CancelRequested, b.meta.CompletedAt = "cancelled", true, &at
	b.requests, b.hasRequests = nil, false
	b.registered = false
	return nil
}

func (s *repMemStore) get(id string) (*memBatch, error) {
	b, ok := s.batches[id]
	if !ok {
		return nil, ErrNotFound
	}
	return b, nil
}

func (s *repMemStore) Meta(_ context.Context, id string) (*Meta, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	b, err := s.get(id)
	if err != nil {
		return nil, err
	}
	m := b.meta
	m.Accepted, m.Counts = b.accepted, b.counts()
	return &m, nil
}

func (b *memBatch) counts() (c Counts) {
	for _, r := range b.results {
		switch r.Status {
		case "success":
			c.Completed++
		case "error":
			c.Failed++
		case "cancelled":
			c.Cancelled++
		}
	}
	return c
}

func (s *repMemStore) Results(_ context.Context, id string, _, total int) (map[int][]byte, int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	b, err := s.get(id)
	if err != nil {
		return nil, 0, err
	}
	out := make(map[int][]byte, len(b.results))
	for index, r := range b.results {
		if out[index], err = json.Marshal(r); err != nil {
			return nil, 0, err
		}
	}
	return out, total, nil
}

func (s *repMemStore) Started(_ context.Context, id string) (map[int]bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	b, err := s.get(id)
	if err != nil {
		return nil, err
	}
	out := make(map[int]bool, len(b.started))
	for k := range b.started {
		out[k] = true
	}
	return out, nil
}

func (s *repMemStore) Requests(_ context.Context, id string) ([]*models.ChatCompletionRequest, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	b, err := s.get(id)
	if err != nil {
		return nil, err
	}
	if !b.hasRequests {
		return nil, ErrNotFound
	}
	return b.requests, nil
}

func (s *repMemStore) Claim(_ context.Context, id, owner string, ttl time.Duration) (Lease, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	b, err := s.get(id)
	if err != nil || b.meta.CompletedAt != nil || !b.accepted {
		return Lease{}, ErrNotFound
	}
	if b.leaseLive() {
		return Lease{}, ErrLeaseHeld
	}
	b.fence++
	b.leaseOwner, b.leaseFence, b.leaseExpiry = owner, b.fence, time.Now().Add(ttl)
	return Lease{ID: id, Owner: owner, Fence: b.fence}, nil
}

func (s *repMemStore) Renew(_ context.Context, l Lease, ttl, _ time.Duration) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	b, err := s.get(l.ID)
	if err != nil || !b.holds(l) {
		return ErrLeaseLost
	}
	b.leaseExpiry = time.Now().Add(ttl)
	return nil
}

func (s *repMemStore) Release(_ context.Context, l Lease) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if b, err := s.get(l.ID); err == nil && b.holds(l) {
		b.leaseOwner = ""
	}
	return nil
}

func (s *repMemStore) Unleased(_ context.Context) ([]string, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var ids []string
	for id, b := range s.batches {
		if b.registered && b.accepted && b.meta.CompletedAt == nil && !b.leaseLive() {
			ids = append(ids, id)
		}
	}
	sort.Strings(ids)
	return ids, nil
}

func (s *repMemStore) MarkStarted(_ context.Context, l Lease, idx int, _ time.Duration) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	b, err := s.get(l.ID)
	if err != nil || !b.holds(l) {
		return false, ErrLeaseLost
	}
	if b.meta.CancelRequested {
		return false, ErrCancelled
	}
	if _, done := b.started[idx]; done {
		return false, nil
	}
	b.started[idx] = l.Fence
	return true, nil
}

func (s *repMemStore) SetResult(_ context.Context, l Lease, idx int, r *Result, _ time.Duration) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	b, err := s.get(l.ID)
	if err != nil || !b.holds(l) {
		return ErrLeaseLost
	}
	if _, done := b.results[idx]; !done {
		c := *r
		b.results[idx] = &c
	}
	return nil
}

func (s *repMemStore) Cancel(_ context.Context, id string) (*Meta, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	b, err := s.get(id)
	if err != nil {
		return nil, err
	}
	if b.meta.CompletedAt == nil {
		b.meta.CancelRequested = true
		if b.meta.Status == "processing" {
			b.meta.Status = "cancelled"
		}
	}
	m := b.meta
	m.Accepted = b.accepted
	return &m, nil
}

func (s *repMemStore) Finish(_ context.Context, l Lease, at time.Time, _ time.Duration) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	b, err := s.get(l.ID)
	if err != nil || !b.holds(l) {
		return ErrLeaseLost
	}
	if b.meta.Status == "processing" {
		b.meta.Status = "completed"
	}
	b.meta.CompletedAt = &at
	b.requests, b.hasRequests = nil, false
	b.leaseOwner = ""
	return nil
}

func (s *repMemStore) List(_ context.Context, owner string) ([]ListRow, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	rows := make([]ListRow, 0, len(s.batches))
	for _, b := range s.batches {
		if !b.accepted {
			continue
		}
		if owner != "" && b.meta.Owner != owner {
			continue
		}
		row := ListRow{
			ID:          b.meta.ID,
			Status:      b.meta.Status,
			OrgID:       b.meta.Owner,
			KeyID:       b.meta.KeyID,
			Total:       b.meta.Total,
			CreatedAt:   b.meta.CreatedAt,
			CompletedAt: b.meta.CompletedAt,
			keyPrint:    b.meta.KeyPrint,
			Counts:      b.counts(),
		}
		if row.Status == "completed" && row.Total > 0 && row.Counts.Failed == row.Total {
			row.Status = "failed"
		}
		rows = append(rows, row)
	}
	sort.Slice(rows, func(i, j int) bool { return rows[i].ID < rows[j].ID })
	return rows, nil
}
