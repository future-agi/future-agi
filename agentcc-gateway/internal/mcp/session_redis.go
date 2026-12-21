package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"strconv"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

const (
	defaultRedisOpTimeout            = 5 * time.Second
	maxExpiredSessionIndexPruneBatch = 64
)

// redisSessionBackend stores MCP sessions in Redis with sliding idle TTL so
// any gateway replica accepts follow-up requests for a session initialized on
// another replica or prior to a replica restart:
//
//	{id}:session  string  JSON storedSession with PX TTL
//	sessions      zset    session IDs scored by expiry time (Unix ms)
type redisSessionBackend struct {
	client *redisstate.Client
	prefix string
	ttl    time.Duration
	exec   func(fn func(rdb redis.UniversalClient) error) error
}

func newRedisSessionBackend(client *redisstate.Client, prefix string, ttl time.Duration) *redisSessionBackend {
	if prefix == "" {
		prefix = "agentcc:mcp:v1:"
	}
	b := &redisSessionBackend{
		client: client,
		prefix: prefix,
		ttl:    ttl,
	}
	if client != nil {
		b.exec = client.Do
	}
	return b
}

func (b *redisSessionBackend) sessionKey(id string) string { return b.prefix + "{" + id + "}:session" }
func (b *redisSessionBackend) indexKey() string            { return b.prefix + "sessions" }

func (b *redisSessionBackend) ttlMs() int64 {
	ms := b.ttl.Milliseconds()
	if b.ttl > 0 && ms <= 0 {
		ms = 1
	}
	return ms
}

func (b *redisSessionBackend) do(op string, fn func(rdb redis.UniversalClient) error) error {
	if b.exec == nil {
		return &StoreError{Op: op}
	}
	if err := b.exec(fn); err != nil {
		return &StoreError{Op: op, CircuitOpen: errors.Is(err, redisstate.ErrCircuitOpen)}
	}
	return nil
}

type redisStoredSession struct {
	ID            string             `json:"id"`
	ClientInfo    Implementation     `json:"client_info"`
	Capabilities  ClientCapabilities `json:"capabilities"`
	CreatedAtNano int64              `json:"created_at_nano"`
	LastUsedNano  int64              `json:"last_used_nano"`
}

var (
	// mcpGetTouchScript reads a session and extends its idle TTL atomically.
	// Returns an empty string when missing so callers never hit redis.Nil.
	mcpGetTouchScript = redis.NewScript(`
local raw = redis.call('GET', KEYS[1])
if not raw then return '' end
local ttl = tonumber(ARGV[1])
if ttl > 0 then
  redis.call('PEXPIRE', KEYS[1], ttl)
end
return raw
`)
	mcpTouchScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
local ttl = tonumber(ARGV[1])
if ttl > 0 then
  redis.call('PEXPIRE', KEYS[1], ttl)
end
return 1
`)
	mcpIndexAddAndPruneScript = redis.NewScript(`
redis.call('ZADD', KEYS[1], tonumber(ARGV[1]), ARGV[2])
local expired = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[3], 'LIMIT', 0, tonumber(ARGV[4]))
if #expired > 0 then
  redis.call('ZREM', KEYS[1], unpack(expired))
end
return 1
`)
)

func (b *redisSessionBackend) indexAddAndPrune(ctx context.Context, op, id string, ttl time.Duration) {
	now := time.Now()
	expiresAtMs := now.Add(ttl).UnixMilli()
	_ = b.do(op, func(rdb redis.UniversalClient) error {
		return mcpIndexAddAndPruneScript.Run(ctx, rdb,
			[]string{b.indexKey()},
			strconv.FormatInt(expiresAtMs, 10),
			id,
			strconv.FormatInt(now.UnixMilli(), 10),
			maxExpiredSessionIndexPruneBatch,
		).Err()
	})
}

func (b *redisSessionBackend) create(s *Session) error {
	payload, err := json.Marshal(redisStoredSession{
		ID:            s.ID,
		ClientInfo:    s.ClientInfo,
		Capabilities:  s.Capabilities,
		CreatedAtNano: s.CreatedAt.UnixNano(),
		LastUsedNano:  s.lastUsed.Load(),
	})
	if err != nil {
		return &StoreError{Op: "create"}
	}

	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	if err := b.do("create", func(rdb redis.UniversalClient) error {
		return rdb.Set(ctx, b.sessionKey(s.ID), payload, b.ttl).Err()
	}); err != nil {
		return err
	}

	b.indexAddAndPrune(ctx, "create_index", s.ID, b.ttl)
	return nil
}

func (b *redisSessionBackend) get(id string) (*Session, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var raw string
	if err := b.do("get", func(rdb redis.UniversalClient) error {
		got, err := mcpGetTouchScript.Run(ctx, rdb, []string{b.sessionKey(id)}, b.ttlMs()).Text()
		if err != nil {
			return err
		}
		raw = got
		return nil
	}); err != nil {
		return nil, err
	}
	if raw == "" {
		return nil, nil
	}

	var rec redisStoredSession
	if err := json.Unmarshal([]byte(raw), &rec); err != nil {
		return nil, &StoreError{Op: "get_decode"}
	}

	s := &Session{
		ID:           rec.ID,
		ClientInfo:   rec.ClientInfo,
		Capabilities: rec.Capabilities,
		CreatedAt:    time.Unix(0, rec.CreatedAtNano),
	}
	s.Touch()

	b.indexAddAndPrune(ctx, "get_index", id, b.ttl)
	return s, nil
}

func (b *redisSessionBackend) touch(id string) error {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var alive bool
	if err := b.do("touch", func(rdb redis.UniversalClient) error {
		n, err := mcpTouchScript.Run(ctx, rdb, []string{b.sessionKey(id)}, b.ttlMs()).Int64()
		if err != nil {
			return err
		}
		alive = n == 1
		return nil
	}); err != nil {
		return err
	}
	if alive {
		b.indexAddAndPrune(ctx, "touch_index", id, b.ttl)
	}
	return nil
}

func (b *redisSessionBackend) delete(id string) error {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	if err := b.do("delete", func(rdb redis.UniversalClient) error {
		return rdb.Del(ctx, b.sessionKey(id)).Err()
	}); err != nil {
		return err
	}
	_ = b.do("delete_index", func(rdb redis.UniversalClient) error {
		return rdb.ZRem(ctx, b.indexKey(), id).Err()
	})
	return nil
}

func (b *redisSessionBackend) count() (int, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	nowMs := time.Now().UnixMilli()
	var count int
	if err := b.do("count", func(rdb redis.UniversalClient) error {
		pipe := rdb.Pipeline()
		pipe.ZRemRangeByScore(ctx, b.indexKey(), "-inf", strconv.FormatInt(nowMs, 10))
		card := pipe.ZCard(ctx, b.indexKey())
		if _, err := pipe.Exec(ctx); err != nil {
			return err
		}
		n, err := card.Result()
		if err != nil {
			return err
		}
		count = int(n)
		return nil
	}); err != nil {
		return 0, err
	}
	return count, nil
}

// Save implements SessionStore so Streamable HTTP sealed session records
// persist in Redis across replicas.
func (b *redisSessionBackend) Save(ctx context.Context, id string, data []byte, ttl time.Duration) error {
	if ttl <= 0 {
		ttl = b.ttl
	}
	opCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), defaultRedisOpTimeout)
	defer cancel()
	if err := b.do("save", func(rdb redis.UniversalClient) error {
		return rdb.Set(opCtx, b.sessionKey(id), data, ttl).Err()
	}); err != nil {
		return err
	}
	b.indexAddAndPrune(opCtx, "save_index", id, ttl)
	return nil
}

// Load implements SessionStore.
func (b *redisSessionBackend) Load(ctx context.Context, id string) ([]byte, bool, error) {
	opCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), defaultRedisOpTimeout)
	defer cancel()
	var raw []byte
	var found bool
	if err := b.do("load", func(rdb redis.UniversalClient) error {
		val, err := rdb.Get(opCtx, b.sessionKey(id)).Bytes()
		if errors.Is(err, redis.Nil) {
			return nil
		}
		if err != nil {
			return err
		}
		raw = val
		found = true
		return nil
	}); err != nil {
		return nil, false, err
	}
	return raw, found, nil
}

// Delete implements SessionStore.
func (b *redisSessionBackend) Delete(ctx context.Context, id string) error {
	return b.delete(id)
}
