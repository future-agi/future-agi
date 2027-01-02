package policy

import (
	"context"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/redis/go-redis/v9"
)

const (
	defaultHistoryTTL     = 2 * time.Hour
	defaultMaxMemoryRuns  = 10000
	defaultMaxToolsPerRun = 256
)

// RunHistoryStore persists the set of tool names previously executed in a run
// so 2-tool combo policies can detect dangerous sequences across calls.
type RunHistoryStore interface {
	Seen(ctx context.Context, orgID, runID string) ([]string, error)
	Record(ctx context.Context, orgID, runID string, toolNames []string) error
}

// MemoryRunHistoryStore is a bounded, TTL-expiring in-memory RunHistoryStore
// used when Redis is not configured.
type MemoryRunHistoryStore struct {
	mu      sync.RWMutex
	entries map[string]*memRunEntry
	ttl     time.Duration
	maxRuns int
	now     func() time.Time
}

type memRunEntry struct {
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
		entries: make(map[string]*memRunEntry),
		ttl:     ttl,
		maxRuns: defaultMaxMemoryRuns,
		now:     now,
	}
}

func memRunKey(orgID, runID string) string {
	return orgID + "\x00" + runID
}

// Seen returns the tool names previously recorded for (orgID, runID).
func (m *MemoryRunHistoryStore) Seen(_ context.Context, orgID, runID string) ([]string, error) {
	if orgID == "" || runID == "" {
		return nil, nil
	}
	key := memRunKey(orgID, runID)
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

// Record records toolNames into the history of (orgID, runID).
func (m *MemoryRunHistoryStore) Record(_ context.Context, orgID, runID string, toolNames []string) error {
	if orgID == "" || runID == "" || len(toolNames) == 0 {
		return nil
	}
	key := memRunKey(orgID, runID)
	now := m.now()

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

	entry, ok := m.entries[key]
	if !ok || now.After(entry.expiresAt) {
		entry = &memRunEntry{tools: make(map[string]struct{}, len(toolNames))}
		m.entries[key] = entry
	}
	entry.expiresAt = now.Add(m.ttl)
	for _, t := range toolNames {
		if t == "" {
			continue
		}
		if len(entry.tools) >= defaultMaxToolsPerRun {
			break
		}
		entry.tools[t] = struct{}{}
	}
	return nil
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

func (r *RedisRunHistoryStore) key(orgID, runID string) string {
	return r.prefix + "mcp:v1:policy:run:{" + orgID + "}:" + runID
}

// Seen fetches all tool names recorded in the run's Redis set.
func (r *RedisRunHistoryStore) Seen(ctx context.Context, orgID, runID string) ([]string, error) {
	if orgID == "" || runID == "" {
		return nil, nil
	}
	var members []string
	err := r.client.Run(func(rdb redis.UniversalClient) error {
		var err error
		members, err = rdb.SMembers(ctx, r.key(orgID, runID)).Result()
		return err
	})
	if err != nil {
		return nil, err
	}
	return members, nil
}

// Record adds toolNames to the run's Redis set and refreshes its TTL.
func (r *RedisRunHistoryStore) Record(ctx context.Context, orgID, runID string, toolNames []string) error {
	if orgID == "" || runID == "" || len(toolNames) == 0 {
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
	k := r.key(orgID, runID)
	return r.client.Run(func(rdb redis.UniversalClient) error {
		pipe := rdb.Pipeline()
		pipe.SAdd(ctx, k, members...)
		pipe.Expire(ctx, k, r.ttl)
		_, err := pipe.Exec(ctx)
		return err
	})
}
