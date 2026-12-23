package responses

import (
	"context"
	"errors"
	"strconv"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

const defaultRedisOpTimeout = 5 * time.Second

// redisBackend stores Responses API records in Redis under {org_id:id}:resp
// hashes with native TTL expiration so any gateway replica can read or delete
// them while keeping identical upstream response IDs isolated per org.
type redisBackend struct {
	client          *redisstate.Client
	prefix          string
	ttl             time.Duration
	maxPayloadBytes int
	exec            func(fn func(rdb redis.UniversalClient) error) error
}

func newRedisBackend(client *redisstate.Client, prefix string, ttl time.Duration) *redisBackend {
	b := &redisBackend{
		client:          client,
		prefix:          prefix,
		ttl:             ttl,
		maxPayloadBytes: DefaultMaxPayloadBytes,
	}
	if client != nil {
		b.exec = client.Do
	}
	return b
}

func (b *redisBackend) respKey(orgID, id string) string {
	return b.prefix + "{" + orgID + ":" + id + "}:resp"
}

func (b *redisBackend) do(op string, fn func(rdb redis.UniversalClient) error) error {
	if b.exec == nil {
		return &StoreError{Op: op}
	}
	if err := b.exec(fn); err != nil {
		return &StoreError{Op: op, CircuitOpen: errors.Is(err, redisstate.ErrCircuitOpen)}
	}
	return nil
}

var (
	respPutScript = redis.NewScript(`
redis.call('HSET', KEYS[1], 'org_id', ARGV[1], 'body', ARGV[2], 'created_ns', ARGV[3], 'expires_ns', ARGV[4])
local ttl = tonumber(ARGV[5])
if ttl > 0 then
  redis.call('PEXPIRE', KEYS[1], ttl)
end
return 1
`)
	respDeleteScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
local stored_org = redis.call('HGET', KEYS[1], 'org_id') or ''
if stored_org ~= ARGV[1] then
  return 0
end
redis.call('DEL', KEYS[1])
return 1
`)
)

func (b *redisBackend) payloadLimit() int {
	if b.maxPayloadBytes > 0 {
		return b.maxPayloadBytes
	}
	return DefaultMaxPayloadBytes
}

func (b *redisBackend) put(rec *StoredResponse) error {
	if len(rec.Body) > b.payloadLimit() {
		return ErrPayloadTooLarge
	}
	ttlMs := b.ttl.Milliseconds()
	if b.ttl > 0 && ttlMs <= 0 {
		ttlMs = 1
	}

	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	return b.do("put", func(rdb redis.UniversalClient) error {
		return respPutScript.Run(ctx, rdb,
			[]string{b.respKey(rec.OrgID, rec.ID)},
			rec.OrgID,
			rec.Body,
			strconv.FormatInt(rec.CreatedAt.UnixNano(), 10),
			strconv.FormatInt(rec.ExpiresAt.UnixNano(), 10),
			ttlMs,
		).Err()
	})
}

func (b *redisBackend) get(id, orgID string) (*StoredResponse, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var result *StoredResponse
	err := b.do("get", func(rdb redis.UniversalClient) error {
		fields, err := rdb.HGetAll(ctx, b.respKey(orgID, id)).Result()
		if err != nil {
			return err
		}
		if len(fields) == 0 {
			return nil
		}
		storedOrg := fields["org_id"]
		if storedOrg != orgID {
			return nil
		}
		createdNs, _ := strconv.ParseInt(fields["created_ns"], 10, 64)
		expiresNs, _ := strconv.ParseInt(fields["expires_ns"], 10, 64)
		expiresAt := time.Unix(0, expiresNs)
		if expiresNs > 0 && time.Now().After(expiresAt) {
			return nil
		}
		result = &StoredResponse{
			ID:        id,
			OrgID:     storedOrg,
			Body:      []byte(fields["body"]),
			CreatedAt: time.Unix(0, createdNs),
			ExpiresAt: expiresAt,
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return result, nil
}

func (b *redisBackend) delete(id, orgID string) (bool, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var deleted bool
	err := b.do("delete", func(rdb redis.UniversalClient) error {
		n, err := respDeleteScript.Run(ctx, rdb, []string{b.respKey(orgID, id)}, orgID).Int64()
		if err != nil {
			return err
		}
		deleted = n == 1
		return nil
	})
	if err != nil {
		return false, err
	}
	return deleted, nil
}
