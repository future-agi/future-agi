package redisstate

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"sync"
	"time"

	"github.com/redis/go-redis/v9"
)

const (
	IdempotencyTTL        = 24 * time.Hour
	IdempotencyInProgress = "in_progress"
	IdempotencyFinished   = "finished"
	// Bound individual responses as well as aggregate memory. Oversize
	// outcomes retain a non-replayable tombstone until the original expiry.
	IdempotencyMaxBody    = 1 << 20
	IdempotencyMaxHeaders = 16 << 10
)

var errIdempotencyUnavailable = errors.New("idempotency store unavailable")

// IdempotencyEntry never contains a request body, only its fingerprint and
// the recorded response. Owner fences late completion/release after expiry.
// NonReplayable is a fixed error code, never caller-controlled text.
type IdempotencyEntry struct {
	Owner         string      `json:"owner"`
	Fingerprint   string      `json:"fingerprint"`
	State         string      `json:"state"`
	Status        int         `json:"status,omitempty"`
	Headers       http.Header `json:"headers,omitempty"`
	Body          []byte      `json:"body,omitempty"`
	NonReplayable string      `json:"non_replayable,omitempty"`
}

// IdempotencyStore must not evict an unexpired claim or finished outcome.
// A configured shared store never falls back to process-local state on error.
type IdempotencyStore interface {
	Claim(context.Context, string, string, string, string) (IdempotencyEntry, bool, error)
	Finish(context.Context, string, string, string, IdempotencyEntry) error
	Release(context.Context, string, string, string) error
}

func (e IdempotencyEntry) clone() IdempotencyEntry {
	e.Headers = e.Headers.Clone()
	e.Body = append([]byte(nil), e.Body...)
	return e
}

func idempotencySize(e IdempotencyEntry) int {
	size := len(e.Body)
	for name, values := range e.Headers {
		size += len(name)
		for _, value := range values {
			size += len(value)
		}
	}
	return size
}

func terminalIdempotency(claim, result IdempotencyEntry) IdempotencyEntry {
	result.Owner, result.Fingerprint, result.State = claim.Owner, claim.Fingerprint, IdempotencyFinished
	if len(result.Body) > IdempotencyMaxBody || idempotencySize(result)-len(result.Body) > IdempotencyMaxHeaders {
		result.NonReplayable = "idempotency_response_not_replayable"
	}
	if result.NonReplayable != "" {
		result.Body, result.Headers = nil, nil
	}
	return result.clone()
}

type memoryIdempotencyEntry struct {
	entry   IdempotencyEntry
	expires time.Time
}

// MemoryIdempotencyStore is for tests and a single node without Redis. It has
// no restart durability: multi-node deployments must configure shared Redis.
// A full store refuses new work instead of risking a second charge by LRU
// eviction. Metadata is count-bounded; response data is also byte-bounded.
type MemoryIdempotencyStore struct {
	mu       sync.Mutex
	entries  map[string]memoryIdempotencyEntry
	capacity int
	maxBytes int
	bytes    int
	now      func() time.Time
}

func NewMemoryIdempotencyStore(capacity int, now func() time.Time) *MemoryIdempotencyStore {
	if capacity <= 0 {
		capacity = 4096
	}
	if now == nil {
		now = time.Now
	}
	return &MemoryIdempotencyStore{entries: make(map[string]memoryIdempotencyEntry), capacity: capacity, maxBytes: 64 << 20, now: now}
}

func idempotencyScope(org, key string) string { return org + "\x00" + key }

func (s *MemoryIdempotencyStore) prune() {
	now := s.now()
	for key, value := range s.entries {
		if !now.Before(value.expires) {
			s.bytes -= idempotencySize(value.entry)
			delete(s.entries, key)
		}
	}
}

func (s *MemoryIdempotencyStore) Claim(ctx context.Context, org, key, fingerprint, owner string) (IdempotencyEntry, bool, error) {
	if err := ctx.Err(); err != nil {
		return IdempotencyEntry{}, false, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.prune()
	scope := idempotencyScope(org, key)
	if value, ok := s.entries[scope]; ok {
		return value.entry.clone(), false, nil
	}
	if len(s.entries) >= s.capacity {
		return IdempotencyEntry{}, false, errIdempotencyUnavailable
	}
	entry := IdempotencyEntry{Owner: owner, Fingerprint: fingerprint, State: IdempotencyInProgress}
	s.entries[scope] = memoryIdempotencyEntry{entry: entry, expires: s.now().Add(IdempotencyTTL)}
	return entry, true, nil
}

func (s *MemoryIdempotencyStore) Finish(ctx context.Context, org, key, owner string, result IdempotencyEntry) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.prune()
	scope := idempotencyScope(org, key)
	value, ok := s.entries[scope]
	if !ok || value.entry.Owner != owner || value.entry.State != IdempotencyInProgress {
		return nil
	}
	result = terminalIdempotency(value.entry, result)
	if s.bytes+idempotencySize(result) > s.maxBytes {
		result.Body, result.Headers = nil, nil
		result.NonReplayable = "idempotency_response_not_replayable"
	}
	s.bytes += idempotencySize(result)
	value.entry = result
	s.entries[scope] = value
	return nil
}

func (s *MemoryIdempotencyStore) Release(ctx context.Context, org, key, owner string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	scope := idempotencyScope(org, key)
	if value, ok := s.entries[scope]; ok && value.entry.Owner == owner && value.entry.State == IdempotencyInProgress {
		delete(s.entries, scope)
	}
	return nil
}

type RedisIdempotencyStore struct {
	client *Client
	prefix string
}

func NewRedisIdempotencyStore(client *Client, prefix string) *RedisIdempotencyStore {
	if prefix == "" {
		prefix = "agentcc:"
	}
	return &RedisIdempotencyStore{client: client, prefix: prefix + "idempotency:"}
}

func (s *RedisIdempotencyStore) storageKey(org, key string) string {
	orgHash, keyHash := sha256.Sum256([]byte(org)), sha256.Sum256([]byte(key))
	return s.prefix + "{" + hex.EncodeToString(orgHash[:]) + "}:" + hex.EncodeToString(keyHash[:])
}

// idempotencyClaimTimeout bounds a claim's Redis calls together.
const idempotencyClaimTimeout = 2 * time.Second

func (s *RedisIdempotencyStore) Claim(ctx context.Context, org, key, fingerprint, owner string) (IdempotencyEntry, bool, error) {
	if s.client == nil {
		return IdempotencyEntry{}, false, errIdempotencyUnavailable
	}
	entry := IdempotencyEntry{Owner: owner, Fingerprint: fingerprint, State: IdempotencyInProgress}
	data, err := json.Marshal(entry)
	if err != nil {
		return IdempotencyEntry{}, false, errIdempotencyUnavailable
	}
	storageKey := s.storageKey(org, key)
	// A caller's ended deadline is not a Redis failure: see MCPSessionStore.do.
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), idempotencyClaimTimeout)
	defer cancel()
	var existing []byte
	var claimed bool
	err = s.client.Do(func(rdb redis.UniversalClient) error {
		// GET may race expiry or a pre-dispatch release after SET NX lost.
		// Retry only that absent state; transport uncertainty fails closed.
		for i := 0; i < 3; i++ {
			var err error
			claimed, err = rdb.SetNX(ctx, storageKey, data, IdempotencyTTL).Result()
			if err != nil || claimed {
				return err
			}
			existing, err = rdb.Get(ctx, storageKey).Bytes()
			if err != redis.Nil {
				return err
			}
		}
		return errIdempotencyUnavailable
	})
	if err != nil {
		return IdempotencyEntry{}, false, errIdempotencyUnavailable
	}
	if claimed {
		return entry, true, nil
	}
	if json.Unmarshal(existing, &entry) != nil || entry.Owner == "" || entry.Fingerprint == "" || (entry.State != IdempotencyInProgress && entry.State != IdempotencyFinished) {
		return IdempotencyEntry{}, false, errIdempotencyUnavailable
	}
	return entry, false, nil
}

// Both terminal operations compare the immutable owner and in-progress state.
// Finish preserves the remaining TTL rather than starting another 24 hours.
const finishIdempotencyLua = `
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local current = cjson.decode(raw)
if current.owner ~= ARGV[1] or current.state ~= 'in_progress' then return 0 end
local ttl = redis.call('PTTL', KEYS[1])
if ttl <= 0 then return 0 end
local outcome = cjson.decode(ARGV[2])
outcome.owner = current.owner
outcome.fingerprint = current.fingerprint
outcome.state = 'finished'
redis.call('SET', KEYS[1], cjson.encode(outcome), 'PX', ttl, 'XX')
return 1
`

const releaseIdempotencyLua = `
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local current = cjson.decode(raw)
if current.owner == ARGV[1] and current.state == 'in_progress' then
  return redis.call('DEL', KEYS[1])
end
return 0
`

func (s *RedisIdempotencyStore) Finish(ctx context.Context, org, key, owner string, result IdempotencyEntry) error {
	if s.client == nil {
		return errIdempotencyUnavailable
	}
	result = terminalIdempotency(IdempotencyEntry{}, result)
	data, err := json.Marshal(result)
	if err != nil {
		return errIdempotencyUnavailable
	}
	return s.client.Do(func(rdb redis.UniversalClient) error {
		return rdb.Eval(ctx, finishIdempotencyLua, []string{s.storageKey(org, key)}, owner, string(data)).Err()
	})
}

func (s *RedisIdempotencyStore) Release(ctx context.Context, org, key, owner string) error {
	if s.client == nil {
		return errIdempotencyUnavailable
	}
	return s.client.Do(func(rdb redis.UniversalClient) error {
		return rdb.Eval(ctx, releaseIdempotencyLua, []string{s.storageKey(org, key)}, owner).Err()
	})
}
