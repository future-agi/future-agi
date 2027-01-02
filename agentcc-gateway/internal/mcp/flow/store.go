package flow

import (
	"context"
	"encoding/json"
	"errors"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/redis/go-redis/v9"
)

const (
	defaultTaintTTL      = 2 * time.Hour
	defaultMaxMemoryRuns = 10000
	maxSourcesPerRun     = 32
)

// TaintSource describes one event that tainted a run.
type TaintSource struct {
	Tool   string    `json:"tool"`
	Server string    `json:"server,omitempty"`
	Reason string    `json:"reason"`
	At     time.Time `json:"at"`
}

// TaintState is the persisted taint record for a single (org, run).
type TaintState struct {
	Tainted   bool          `json:"tainted"`
	Sources   []TaintSource `json:"sources,omitempty"`
	UpdatedAt time.Time     `json:"updated_at"`
}

// TaintStore tracks per-run taint state across tool calls.
type TaintStore interface {
	Get(ctx context.Context, orgID, runID string) (TaintState, error)
	AddSource(ctx context.Context, orgID, runID string, src TaintSource) (TaintState, error)
}

// MemoryTaintStore is a bounded, TTL-expiring in-memory TaintStore used when
// Redis is not configured.
type MemoryTaintStore struct {
	mu      sync.RWMutex
	entries map[string]memTaintEntry
	ttl     time.Duration
	maxRuns int
	now     func() time.Time
}

type memTaintEntry struct {
	state     TaintState
	expiresAt time.Time
}

// NewMemoryTaintStore constructs an in-memory TaintStore.
func NewMemoryTaintStore(ttl time.Duration, now func() time.Time) *MemoryTaintStore {
	if ttl <= 0 {
		ttl = defaultTaintTTL
	}
	if now == nil {
		now = time.Now
	}
	return &MemoryTaintStore{
		entries: make(map[string]memTaintEntry),
		ttl:     ttl,
		maxRuns: defaultMaxMemoryRuns,
		now:     now,
	}
}

func memKey(orgID, runID string) string { return orgID + "\x00" + runID }

// Get returns the current taint state for (orgID, runID).
func (m *MemoryTaintStore) Get(_ context.Context, orgID, runID string) (TaintState, error) {
	if orgID == "" || runID == "" {
		return TaintState{}, nil
	}
	now := m.now()
	m.mu.RLock()
	entry, ok := m.entries[memKey(orgID, runID)]
	m.mu.RUnlock()
	if !ok || now.After(entry.expiresAt) {
		return TaintState{}, nil
	}
	return cloneTaintState(entry.state), nil
}

// AddSource marks (orgID, runID) tainted and appends src (up to maxSourcesPerRun).
func (m *MemoryTaintStore) AddSource(_ context.Context, orgID, runID string, src TaintSource) (TaintState, error) {
	if orgID == "" || runID == "" {
		return TaintState{}, nil
	}
	now := m.now()
	if src.At.IsZero() {
		src.At = now
	}
	key := memKey(orgID, runID)

	m.mu.Lock()
	defer m.mu.Unlock()

	if len(m.entries) >= m.maxRuns {
		for k, e := range m.entries {
			if now.After(e.expiresAt) {
				delete(m.entries, k)
			}
		}
		if len(m.entries) >= m.maxRuns {
			for k := range m.entries {
				delete(m.entries, k)
				break
			}
		}
	}

	var cur TaintState
	if entry, ok := m.entries[key]; ok && !now.After(entry.expiresAt) {
		cur = cloneTaintState(entry.state)
	}
	cur = appendTaintSource(cur, src, now)
	m.entries[key] = memTaintEntry{
		state:     cur,
		expiresAt: now.Add(m.ttl),
	}
	return cloneTaintState(cur), nil
}

// RedisTaintStore persists per-run taint state in Redis under a hash-tagged
// key so multi-replica gateways enforce taint consistently.
type RedisTaintStore struct {
	client *redisstate.Client
	prefix string
	ttl    time.Duration
	now    func() time.Time
}

// NewRedisTaintStore creates a Redis-backed TaintStore, or falls back to an
// in-memory store when client is nil.
func NewRedisTaintStore(client *redisstate.Client, prefix string, ttl time.Duration) TaintStore {
	if client == nil {
		return NewMemoryTaintStore(ttl, nil)
	}
	if ttl <= 0 {
		ttl = defaultTaintTTL
	}
	return &RedisTaintStore{
		client: client,
		prefix: prefix,
		ttl:    ttl,
		now:    time.Now,
	}
}

func (r *RedisTaintStore) key(orgID, runID string) string {
	return r.prefix + "mcp:v1:taint:{" + orgID + "}:" + runID
}

// Get loads the run's taint state from Redis.
func (r *RedisTaintStore) Get(ctx context.Context, orgID, runID string) (TaintState, error) {
	if orgID == "" || runID == "" {
		return TaintState{}, nil
	}
	var raw []byte
	var found bool
	err := r.client.Run(func(rdb redis.UniversalClient) error {
		val, err := rdb.Get(ctx, r.key(orgID, runID)).Bytes()
		if errors.Is(err, redis.Nil) {
			return nil
		}
		if err != nil {
			return err
		}
		raw = val
		found = true
		return nil
	})
	if err != nil {
		return TaintState{}, err
	}
	if !found || len(raw) == 0 {
		return TaintState{}, nil
	}
	var state TaintState
	if err := json.Unmarshal(raw, &state); err != nil {
		return TaintState{}, err
	}
	return state, nil
}

// AddSource merges src into the run's Redis taint state and refreshes its TTL.
func (r *RedisTaintStore) AddSource(ctx context.Context, orgID, runID string, src TaintSource) (TaintState, error) {
	if orgID == "" || runID == "" {
		return TaintState{}, nil
	}
	now := r.now()
	if src.At.IsZero() {
		src.At = now
	}
	cur, err := r.Get(ctx, orgID, runID)
	if err != nil {
		return TaintState{}, err
	}
	updated := appendTaintSource(cur, src, now)
	encoded, err := json.Marshal(updated)
	if err != nil {
		return TaintState{}, err
	}
	err = r.client.Run(func(rdb redis.UniversalClient) error {
		return rdb.Set(ctx, r.key(orgID, runID), encoded, r.ttl).Err()
	})
	if err != nil {
		return TaintState{}, err
	}
	return updated, nil
}

func appendTaintSource(cur TaintState, src TaintSource, now time.Time) TaintState {
	cur.Tainted = true
	cur.UpdatedAt = now
	for _, existing := range cur.Sources {
		if existing.Tool == src.Tool && existing.Reason == src.Reason {
			return cur
		}
	}
	if len(cur.Sources) < maxSourcesPerRun {
		cur.Sources = append(cur.Sources, src)
	}
	return cur
}

func cloneTaintState(in TaintState) TaintState {
	out := in
	if len(in.Sources) > 0 {
		out.Sources = append([]TaintSource(nil), in.Sources...)
	}
	return out
}
