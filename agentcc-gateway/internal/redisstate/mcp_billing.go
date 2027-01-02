package redisstate

import (
	"context"
	"strconv"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"
)

const (
	defaultMCPBillingPrefix  = "agentcc:"
	mcpKeyInFlightSweepLimit = 64
)

func normalizeMCPBillingPrefix(prefix string) string {
	if prefix == "" {
		return defaultMCPBillingPrefix
	}
	return prefix
}

func mcpBillingRedisDo(client *Client, fn func(rdb redis.UniversalClient) error) error {
	if client == nil {
		return ErrCircuitOpen
	}
	return client.Do(fn)
}

// MCPPendingSettlementStore persists failed managed-MCP settle/void items in a
// Redis hash so pending retries survive gateway restarts.
type MCPPendingSettlementStore struct {
	client  *Client
	key     string
	deadKey string
}

// NewMCPPendingSettlementStore creates a Redis-backed durable pending queue
// under <prefix>mcp:pending_settlements with a dead-letter hash under
// <prefix>mcp:dead_settlements.
func NewMCPPendingSettlementStore(client *Client, prefix string) *MCPPendingSettlementStore {
	norm := normalizeMCPBillingPrefix(prefix)
	return &MCPPendingSettlementStore{
		client:  client,
		key:     norm + "mcp:pending_settlements",
		deadKey: norm + "mcp:dead_settlements",
	}
}

// Available reports whether the underlying Redis client is configured and closed-circuit.
func (s *MCPPendingSettlementStore) Available() bool {
	return s != nil && s.client != nil && s.client.Available()
}

// Save stores a serialized pending settle/void record for field.
func (s *MCPPendingSettlementStore) Save(ctx context.Context, field string, payload []byte) error {
	if s == nil {
		return ErrCircuitOpen
	}
	return mcpBillingRedisDo(s.client, func(rdb redis.UniversalClient) error {
		return rdb.HSet(ctx, s.key, field, string(payload)).Err()
	})
}

// Len returns the number of queued durable items currently stored in Redis.
func (s *MCPPendingSettlementStore) Len(ctx context.Context) (int64, error) {
	if s == nil {
		return 0, ErrCircuitOpen
	}
	var n int64
	err := mcpBillingRedisDo(s.client, func(rdb redis.UniversalClient) error {
		var err error
		n, err = rdb.HLen(ctx, s.key).Result()
		return err
	})
	return n, err
}

// All reads every queued field and payload from Redis.
func (s *MCPPendingSettlementStore) All(ctx context.Context) (map[string]string, error) {
	if s == nil {
		return nil, ErrCircuitOpen
	}
	var entries map[string]string
	err := mcpBillingRedisDo(s.client, func(rdb redis.UniversalClient) error {
		var err error
		entries, err = rdb.HGetAll(ctx, s.key).Result()
		return err
	})
	return entries, err
}

// Delete removes field from Redis after it has been replayed or discarded.
func (s *MCPPendingSettlementStore) Delete(ctx context.Context, field string) error {
	if s == nil {
		return ErrCircuitOpen
	}
	return mcpBillingRedisDo(s.client, func(rdb redis.UniversalClient) error {
		return rdb.HDel(ctx, s.key, field).Err()
	})
}

// DeadLetter persists a bounded-retry or corrupt settlement record under
// <prefix>mcp:dead_settlements without a TTL.
func (s *MCPPendingSettlementStore) DeadLetter(ctx context.Context, field string, payload []byte) error {
	if s == nil {
		return ErrCircuitOpen
	}
	return mcpBillingRedisDo(s.client, func(rdb redis.UniversalClient) error {
		return rdb.HSet(ctx, s.deadKey, field, string(payload)).Err()
	})
}

// DeadLetterLen returns the number of entries stored in the dead-letter hash.
func (s *MCPPendingSettlementStore) DeadLetterLen(ctx context.Context) (int64, error) {
	if s == nil {
		return 0, ErrCircuitOpen
	}
	var n int64
	err := mcpBillingRedisDo(s.client, func(rdb redis.UniversalClient) error {
		var err error
		n, err = rdb.HLen(ctx, s.deadKey).Result()
		return err
	})
	return n, err
}

// DeadLetters reads every field and payload from the dead-letter hash.
func (s *MCPPendingSettlementStore) DeadLetters(ctx context.Context) (map[string]string, error) {
	if s == nil {
		return nil, ErrCircuitOpen
	}
	var entries map[string]string
	err := mcpBillingRedisDo(s.client, func(rdb redis.UniversalClient) error {
		var err error
		entries, err = rdb.HGetAll(ctx, s.deadKey).Result()
		return err
	})
	return entries, err
}

var mcpKeyInFlightReserveScript = redis.NewScript(`
local holds_key = KEYS[1]
local exp_key = KEYS[2]
local id = ARGV[1]
local micros = tonumber(ARGV[2])
local expire_at = tonumber(ARGV[3])
local now_ms = tonumber(ARGV[4])
local room = tonumber(ARGV[5])
local key_ttl_ms = tonumber(ARGV[6])

local expired = redis.call('ZRANGEBYSCORE', exp_key, '-inf', now_ms, 'LIMIT', 0, tonumber(ARGV[7]))
for _, eid in ipairs(expired) do
	redis.call('HDEL', holds_key, eid)
	redis.call('ZREM', exp_key, eid)
end

local inflight = 0
for _, v in ipairs(redis.call('HVALS', holds_key)) do
	inflight = inflight + (tonumber(v) or 0)
end

if inflight + micros > room then
	return {0, tostring(inflight)}
end

redis.call('HSET', holds_key, id, ARGV[2])
redis.call('ZADD', exp_key, expire_at, id)
if key_ttl_ms > 0 then
	redis.call('PEXPIRE', holds_key, key_ttl_ms)
	redis.call('PEXPIRE', exp_key, key_ttl_ms)
end
return {1, tostring(inflight + micros)}
`)

var mcpKeyInFlightReleaseScript = redis.NewScript(`
local holds_key = KEYS[1]
local exp_key = KEYS[2]
local id = ARGV[1]
redis.call('HDEL', holds_key, id)
redis.call('ZREM', exp_key, id)
if redis.call('HLEN', holds_key) == 0 then
	redis.call('DEL', holds_key, exp_key)
end
return 1
`)

// MCPKeyInFlightStore atomically coordinates in-flight scoped-key MCP budget
// holds across gateway replicas using a hash+expiry ZSET in Redis.
type MCPKeyInFlightStore struct {
	client *Client
	prefix string
}

// NewMCPKeyInFlightStore returns a shared in-flight hold store using client and prefix.
func NewMCPKeyInFlightStore(client *Client, prefix string) *MCPKeyInFlightStore {
	return &MCPKeyInFlightStore{
		client: client,
		prefix: normalizeMCPBillingPrefix(prefix),
	}
}

func (s *MCPKeyInFlightStore) keys(orgID, keyID string) (holdsKey, expKey string) {
	tag := strings.NewReplacer("{", "_", "}", "_").Replace(orgID + ":" + keyID)
	base := s.prefix + "mcp:key_inflight:{" + tag + "}:"
	return base + "holds", base + "exp"
}

// Reserve atomically sweeps expired holds and checks inflight+micros <= room.
func (s *MCPKeyInFlightStore) Reserve(
	ctx context.Context,
	orgID, keyID, holdID string,
	micros, room int64,
	ttl time.Duration,
	now time.Time,
) (allowed bool, curInFlight int64, err error) {
	if s == nil {
		return false, 0, ErrCircuitOpen
	}
	holdsKey, expKey := s.keys(orgID, keyID)
	nowMs := now.UnixMilli()
	expireAtMs := now.Add(ttl).UnixMilli()
	keyTTLMs := (ttl + time.Minute).Milliseconds()

	var reply []any
	err = mcpBillingRedisDo(s.client, func(rdb redis.UniversalClient) error {
		var err error
		reply, err = mcpKeyInFlightReserveScript.Run(
			ctx,
			rdb,
			[]string{holdsKey, expKey},
			holdID,
			micros,
			expireAtMs,
			nowMs,
			room,
			keyTTLMs,
			mcpKeyInFlightSweepLimit,
		).Slice()
		return err
	})
	if err != nil {
		return false, 0, err
	}
	okInt, inflight := parseKeyInFlightReply(reply)
	return okInt != 0, inflight, nil
}

// Release removes holdID from the shared in-flight hold set.
func (s *MCPKeyInFlightStore) Release(ctx context.Context, orgID, keyID, holdID string) error {
	if s == nil || holdID == "" {
		return nil
	}
	holdsKey, expKey := s.keys(orgID, keyID)
	return mcpBillingRedisDo(s.client, func(rdb redis.UniversalClient) error {
		return mcpKeyInFlightReleaseScript.Run(ctx, rdb, []string{holdsKey, expKey}, holdID).Err()
	})
}

func parseKeyInFlightReply(reply []any) (allowed int64, inflight int64) {
	if len(reply) < 2 {
		return 0, 0
	}
	return asKeyInFlightInt(reply[0]), asKeyInFlightInt(reply[1])
}

func asKeyInFlightInt(v any) int64 {
	switch x := v.(type) {
	case int64:
		return x
	case string:
		n, _ := strconv.ParseInt(x, 10, 64)
		return n
	}
	return 0
}
