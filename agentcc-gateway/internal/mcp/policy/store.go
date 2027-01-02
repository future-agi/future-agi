package policy

import (
	"context"
	"errors"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/redis/go-redis/v9"
)

const (
	defaultHistoryTTL     = 2 * time.Hour
	defaultMaxTotalRuns   = 10000
	defaultMaxRunsPerOrg  = 1024
	defaultMaxToolsPerRun = 1024
)

var errStoreCapacityExceeded = errors.New("mcp policy run history capacity exceeded")

// RunHistoryStore persists the set of tool names previously executed in a run
// or session scope so 2-tool combo policies detect dangerous sequences.
type RunHistoryStore interface {
	Seen(ctx context.Context, orgID, scopeID string) ([]string, error)
	Record(ctx context.Context, orgID, scopeID string, toolNames []string) error
}

// MemoryRunHistoryStore is a bounded, per-org isolated, TTL-expiring in-memory
// RunHistoryStore used when Redis is not configured. It fails closed with
// errStoreCapacityExceeded rather than evicting another org's active entries
// or silently dropping tool names.
type MemoryRunHistoryStore struct {
	mu          sync.RWMutex
	entries     map[string]*memRunEntry
	orgCounts   map[string]int
	ttl         time.Duration
	maxRuns     int
	maxPerOrg   int
	maxToolsRun int
	now         func() time.Time
}

type memRunEntry struct {
	orgID     string
	tools     map[string]struct{}
	expiresAt time.Time
}

// NewMemoryRunHistoryStore creates an in-memory RunHistoryStore.
func NewMemoryRunHistoryStore(ttl time.Duration, now func() time.Time) *MemoryRunHistoryStore {
	if ttl <= 0 {
		ttl = defaultHistoryTTL
	}
	if now == nil {
		now = time.Now
	}
	return &MemoryRunHistoryStore{
		entries:     make(map[string]*memRunEntry),
		orgCounts:   make(map[string]int),
		ttl:         ttl,
		maxRuns:     defaultMaxTotalRuns,
		maxPerOrg:   defaultMaxRunsPerOrg,
		maxToolsRun: defaultMaxToolsPerRun,
		now:         now,
	}
}

func memRunKey(orgID, scopeID string) string {
	return orgID + "\x00" + scopeID
}

// Seen returns the tool names previously recorded for (orgID, scopeID).
func (m *MemoryRunHistoryStore) Seen(_ context.Context, orgID, scopeID string) ([]string, error) {
	if orgID == "" || scopeID == "" {
		return nil, nil
	}
	key := memRunKey(orgID, scopeID)
	now := m.now()

	m.mu.RLock()
	entry, ok := m.entries[key]
	if !ok || now.After(entry.expiresAt) {
		m.mu.RUnlock()
		return nil, nil
	}
	out := make([]string, 0, len(entry.tools))
	for name := range entry.tools {
		out = append(out, name)
	}
	m.mu.RUnlock()
	return out, nil
}

// Record records toolNames into the history of (orgID, scopeID).
func (m *MemoryRunHistoryStore) Record(_ context.Context, orgID, scopeID string, toolNames []string) error {
	if orgID == "" || scopeID == "" || len(toolNames) == 0 {
		return nil
	}
	key := memRunKey(orgID, scopeID)
	now := m.now()

	m.mu.Lock()
	defer m.mu.Unlock()

	entry, ok := m.entries[key]
	if ok && now.After(entry.expiresAt) {
		delete(m.entries, key)
		m.decrementOrgLocked(entry.orgID)
		ok = false
	}

	if !ok {
		if m.orgCounts[orgID] >= m.maxPerOrg || len(m.entries) >= m.maxRuns {
			m.pruneExpiredLocked(now)
		}
		if m.orgCounts[orgID] >= m.maxPerOrg || len(m.entries) >= m.maxRuns {
			return errStoreCapacityExceeded
		}
		entry = &memRunEntry{
			orgID: orgID,
			tools: make(map[string]struct{}, len(toolNames)),
		}
		m.entries[key] = entry
		m.orgCounts[orgID]++
	}

	entry.expiresAt = now.Add(m.ttl)
	for _, t := range toolNames {
		if t == "" {
			continue
		}
		if _, exists := entry.tools[t]; exists {
			continue
		}
		if len(entry.tools) >= m.maxToolsRun {
			return errStoreCapacityExceeded
		}
		entry.tools[t] = struct{}{}
	}
	return nil
}

func (m *MemoryRunHistoryStore) pruneExpiredLocked(now time.Time) {
	for k, e := range m.entries {
		if now.After(e.expiresAt) {
			delete(m.entries, k)
			m.decrementOrgLocked(e.orgID)
		}
	}
}

func (m *MemoryRunHistoryStore) decrementOrgLocked(orgID string) {
	if m.orgCounts[orgID] <= 1 {
		delete(m.orgCounts, orgID)
	} else {
		m.orgCounts[orgID]--
	}
}

// RedisRunHistoryStore stores per-run tool histories in Redis sets under a
// hash-tagged key so combo policies work across gateway replicas.
type RedisRunHistoryStore struct {
	client *redisstate.Client
	prefix string
	ttl    time.Duration
}

// NewRedisRunHistoryStore creates a Redis-backed RunHistoryStore. If client is
// nil, it returns an in-memory fallback store.
func NewRedisRunHistoryStore(client *redisstate.Client, prefix string, ttl time.Duration) RunHistoryStore {
	if client == nil {
		return NewMemoryRunHistoryStore(ttl, nil)
	}
	if ttl <= 0 {
		ttl = defaultHistoryTTL
	}
	return &RedisRunHistoryStore{
		client: client,
		prefix: prefix,
		ttl:    ttl,
	}
}

func (r *RedisRunHistoryStore) key(orgID, scopeID string) string {
	return r.prefix + "mcp:v1:policy:run:{" + orgID + "}:" + scopeID
}

// Seen fetches all tool names recorded in the scope's Redis set.
func (r *RedisRunHistoryStore) Seen(ctx context.Context, orgID, scopeID string) ([]string, error) {
	if orgID == "" || scopeID == "" {
		return nil, nil
	}
	var members []string
	err := r.client.Run(func(rdb redis.UniversalClient) error {
		var err error
		members, err = rdb.SMembers(ctx, r.key(orgID, scopeID)).Result()
		return err
	})
	if err != nil {
		return nil, err
	}
	return members, nil
}

// Record adds toolNames to the scope's Redis set and refreshes its TTL.
func (r *RedisRunHistoryStore) Record(ctx context.Context, orgID, scopeID string, toolNames []string) error {
	if orgID == "" || scopeID == "" || len(toolNames) == 0 {
		return nil
	}
	members := make([]any, 0, len(toolNames))
	for _, t := range toolNames {
		if trimmed := strings.TrimSpace(t); trimmed != "" {
			members = append(members, trimmed)
		}
	}
	if len(members) == 0 {
		return nil
	}
	k := r.key(orgID, scopeID)
	return r.client.Run(func(rdb redis.UniversalClient) error {
		pipe := rdb.Pipeline()
		pipe.SAdd(ctx, k, members...)
		pipe.Expire(ctx, k, r.ttl)
		_, err := pipe.Exec(ctx)
		return err
	})
}
