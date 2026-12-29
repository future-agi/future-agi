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
//
// A record's fields are org_id, body, created_ns, expires_ns, binding (the
// one-way fingerprint of the upstream and its credential), provider, and
// pending ("1" while a background answer is not final). A record written before
// the last three existed is read as finished and cannot be continued. payer says
// who pays for a background answer, until the first read of the final answer
// takes it; a record without it is not billed. finished
// is "1" on a pending record once a final answer that is too large to store was
// read and passed the checks. A deleted
// record keeps the field deleted, which blocks a late write. That mark, and a
// record without a body (a stream that has not ended), have expires_ns 1:
// gateways that predate them then answer a GET 404, not 200 with nothing.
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
	// Sets every field a record has but finished, payer only when there is one. HSET is the first write, so that Redis
	// refuses it at its maxmemory cap: it does not refuse a script's later
	// writes. A record without a body never replaces another.
	respPutScript = redis.NewScript(`
if redis.call('HEXISTS', KEYS[1], 'deleted') == 1 then return 0 end
if ARGV[2] == '' and redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
redis.call('HSET', KEYS[1], 'org_id', ARGV[1], 'body', ARGV[2], 'created_ns', ARGV[3], 'expires_ns', ARGV[4],
  'binding', ARGV[6], 'provider', ARGV[7], 'pending', ARGV[8], unpack(ARGV, 9))
local ttl = tonumber(ARGV[5])
if ttl > 0 then
  redis.call('PEXPIRE', KEYS[1], ttl)
end
return 1
`)
	// Writes only over the snapshot that was polled, and keeps its expiry. An
	// empty body stands for one over the size limit: it changes nothing, but a
	// final one marks the record finished. A Redis at its maxmemory cap refuses
	// the mark, and the caller still gets the answer. Returns 1 when this call
	// set the mark.
	respUpdateScript = redis.NewScript(`
local current = redis.call('HMGET', KEYS[1], 'created_ns', 'body')
if current[1] ~= ARGV[1] or current[2] ~= ARGV[2] then return 0 end
if ARGV[3] == '' then
  if ARGV[4] == '1' then return 0 end
  local set = redis.pcall('HSETNX', KEYS[1], 'finished', '1')
  return type(set) == 'table' and 0 or set
end
redis.call('HSET', KEYS[1], 'body', ARGV[3], 'pending', ARGV[4])
return 0
`)
	// Gives the payer of the response that was read to one caller only. A Redis
	// at its maxmemory cap runs it too: it only removes.
	respTakePayerScript = redis.NewScript(`
local current = redis.call('HMGET', KEYS[1], 'created_ns', 'payer')
if current[1] ~= ARGV[1] or not current[2] then return false end
redis.call('HDEL', KEYS[1], 'payer')
return current[2]
`)
	respDeleteScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 or redis.call('HEXISTS', KEYS[1], 'deleted') == 1 then return 0 end
local stored_org = redis.call('HGET', KEYS[1], 'org_id') or ''
if stored_org ~= ARGV[1] then
  return 0
end
redis.call('DEL', KEYS[1])
redis.call('HSET', KEYS[1], 'deleted', '1', 'expires_ns', '1')
redis.call('PEXPIRE', KEYS[1], ARGV[2])
return 1
`)
)

// ttlMs is how long a record or the mark of a deleted one is kept.
func (b *redisBackend) ttlMs() int64 { return max(b.ttl.Milliseconds(), 1) }

func (b *redisBackend) payloadLimit() int {
	if b.maxPayloadBytes > 0 {
		return b.maxPayloadBytes
	}
	return DefaultMaxPayloadBytes
}

func pendingField(pending bool) string {
	if pending {
		return "1"
	}
	return "0"
}

// put reports false when the org has deleted the ID within the TTL, and for a
// record without a body when the ID has a record.
func (b *redisBackend) put(rec *StoredResponse, payer []byte) (bool, error) {
	if len(rec.Body) > b.payloadLimit() {
		return false, ErrPayloadTooLarge
	}
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	expiresNs := rec.ExpiresAt.UnixNano()
	if len(rec.Body) == 0 {
		expiresNs = 1
	}

	args := []any{
		rec.OrgID,
		rec.Body,
		strconv.FormatInt(rec.CreatedAt.UnixNano(), 10),
		strconv.FormatInt(expiresNs, 10),
		b.ttlMs(),
		rec.ContinuationBinding,
		rec.ProviderID,
		pendingField(rec.Pending),
	}
	if payer != nil {
		args = append(args, "payer", payer)
	}
	var stored bool
	err := b.do("put", func(rdb redis.UniversalClient) error {
		n, err := respPutScript.Run(ctx, rdb, []string{b.respKey(rec.OrgID, rec.ID)}, args...).Int64()
		stored = n == 1
		return err
	})
	return stored && err == nil, err
}

// update reports whether this call marked the record finished.
func (b *redisBackend) update(previous *StoredResponse, body []byte, pending bool) (bool, error) {
	if len(body) > b.payloadLimit() {
		body = nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var first bool
	err := b.do("update", func(rdb redis.UniversalClient) error {
		n, err := respUpdateScript.Run(ctx, rdb,
			[]string{b.respKey(previous.OrgID, previous.ID)},
			strconv.FormatInt(previous.CreatedAt.UnixNano(), 10),
			previous.Body,
			body,
			pendingField(pending),
		).Int64()
		first = n == 1
		return err
	})
	return first, err
}

// takePayer returns the payer of r once, over all replicas, and then nil. After
// an error a later call can still get it, unless only Redis's reply was lost.
func (b *redisBackend) takePayer(r *StoredResponse) ([]byte, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var payer []byte
	err := b.do("take payer", func(rdb redis.UniversalClient) error {
		text, err := respTakePayerScript.Run(ctx, rdb,
			[]string{b.respKey(r.OrgID, r.ID)},
			strconv.FormatInt(r.CreatedAt.UnixNano(), 10),
		).Text()
		if errors.Is(err, redis.Nil) {
			return nil
		}
		payer = []byte(text)
		return err
	})
	if err != nil {
		return nil, err
	}
	return payer, nil
}

// binding returns the continuation binding of a live record, or "".
func (b *redisBackend) binding(id, orgID string) (string, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var binding string
	err := b.do("get", func(rdb redis.UniversalClient) error {
		var err error
		binding, err = rdb.HGet(ctx, b.respKey(orgID, id), "binding").Result()
		if errors.Is(err, redis.Nil) {
			return nil
		}
		return err
	})
	return binding, err
}

// continuationMeta returns the provider ID and binding for any live record
// owned by orgID, including unfinished streams stored without a body.
func (b *redisBackend) continuationMeta(id, orgID string) (providerID, binding string, found bool, err error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	err = b.do("get", func(rdb redis.UniversalClient) error {
		fields, err := rdb.HGetAll(ctx, b.respKey(orgID, id)).Result()
		if err != nil {
			return err
		}
		if len(fields) == 0 || fields["deleted"] != "" || fields["org_id"] != orgID {
			return nil
		}
		if fields["body"] != "" {
			expiresNs, _ := strconv.ParseInt(fields["expires_ns"], 10, 64)
			if expiresNs > 0 && time.Now().After(time.Unix(0, expiresNs)) {
				return nil
			}
		}
		providerID = fields["provider"]
		binding = fields["binding"]
		found = true
		return nil
	})
	if err != nil {
		return "", "", false, err
	}
	return providerID, binding, found, nil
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
		if len(fields) == 0 || fields["deleted"] != "" {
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
			ID:                  id,
			OrgID:               storedOrg,
			Body:                []byte(fields["body"]),
			ContinuationBinding: fields["binding"],
			ProviderID:          fields["provider"],
			Pending:             fields["pending"] == "1",
			CreatedAt:           time.Unix(0, createdNs),
			ExpiresAt:           expiresAt,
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
		n, err := respDeleteScript.Run(ctx, rdb, []string{b.respKey(orgID, id)}, orgID, b.ttlMs()).Int64()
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
