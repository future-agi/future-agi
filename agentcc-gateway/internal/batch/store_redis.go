package batch

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// RedisRunner abstracts redisstate.Client so internal/batch does not import
// internal/redisstate (which imports internal/batch for BatchStore).
type RedisRunner interface {
	Do(fn func(rdb redis.UniversalClient) error) error
	Redis() redis.UniversalClient
}

// RedisStore keeps batches in Redis so every gateway replica sees them. It uses
// the gateway's access-controlled Redis (the redisstate client built from
// cfg.Redis), the same one the video store uses.
//
// Every key of one batch carries the hash tag {id}, so the batch's scripts
// stay on one slot in cluster mode. Keys, under the configured prefix:
//
//	{id}:meta     hash   owner, status, total, max_conc, created_ns, completed_ns, cancel, fence, accepted, request_hash, key_id, key_print, caller
//	{id}:req      string the requests (deleted when the batch is terminal)
//	{id}:res      hash   item index -> result JSON or a reference (first write wins)
//	{id}:res:parts hash  pieces of large results
//	{id}:started  hash   item index -> fence that sent it upstream
//	{id}:lease    string "owner:fence", with a TTL; the executor's lease
//	{id}:used     string marks the id as used until CreatedAt + maxAge, so an id
//	                     derived from an idempotency key is not reused when the
//	                     batch's other keys expire earlier
//	pending       set    ids of unfinished batches, for the reaper
//
// The at-most-once guarantee rests on {id}:started (and {id}:res) staying in
// Redis: the Redis must run with maxmemory-policy noeviction, as the video store
// already requires.
//
// Per-batch keys expire by CreatedAt + maxAge while unfinished; terminal
// batches get a separate retention period. Request bodies and results are held
// under this prefix only. No error this store returns carries a body, a result, a key or a
// Redis error text: a Redis failure surfaces only as a *StoreError.
type RedisStore struct {
	client RedisRunner
	prefix string
	// exec runs a Redis operation through the client's circuit breaker. A field,
	// so tests can make Redis fail.
	exec func(fn func(rdb redis.UniversalClient) error) error
}

// NewRedisStore creates a store whose keys start with prefix.
func NewRedisStore(client RedisRunner, prefix string) *RedisStore {
	return &RedisStore{client: client, prefix: prefix, exec: client.Do}
}

// StoreError is how any Redis failure surfaces. It deliberately carries neither
// the Redis error (which can name a key) nor any value, and it does not wrap
// one, so nothing that logs or reports the error (the log, Sentry) can learn a
// batch id, a prompt or a result from it.
type StoreError struct {
	Op          string
	CircuitOpen bool
}

func (e *StoreError) Error() string {
	if e.CircuitOpen {
		return "batch store " + e.Op + ": redis unavailable (circuit open)"
	}
	return "batch store " + e.Op + ": redis operation failed"
}

func (s *RedisStore) key(id, name string) string        { return s.prefix + "{" + id + "}:" + name }
func (s *RedisStore) pendingKey() string                { return s.prefix + "pending" }
func (s *RedisStore) indexAllKey() string               { return s.prefix + "index:all" }
func (s *RedisStore) indexOwnerKey(owner string) string { return s.prefix + "index:owner:" + owner }

func (s *RedisStore) do(op string, fn func(rdb redis.UniversalClient) error) error {
	err := s.exec(fn)
	if err == nil {
		return nil
	}
	return &StoreError{Op: op, CircuitOpen: strings.Contains(err.Error(), "circuit")}
}

var (
	claimScript = redis.NewScript(`
local remaining = redis.call('PTTL', KEYS[1])
if remaining <= 0 then return 0 end
if redis.call('HEXISTS', KEYS[1], 'completed_ns') == 1 then return 0 end
if redis.call('HEXISTS', KEYS[1], 'accepted') == 0 then return 0 end
if redis.call('EXISTS', KEYS[2]) == 1 then return -2 end
local fence = redis.call('HINCRBY', KEYS[1], 'fence', 1)
redis.call('SET', KEYS[2], ARGV[1] .. ':' .. fence, 'PX', math.min(remaining, tonumber(ARGV[2])))
return fence
`)
	// Upload to a private string in the batch slot. Each offset can be
	// retried. Only the first piece creates a key, always with an expiry.
	requestPieceScript = redis.NewScript(`
local off = tonumber(ARGV[1])
if off == 0 then
  redis.call('SET', KEYS[1], ARGV[2], 'PX', ARGV[3])
else
  if redis.call('STRLEN', KEYS[1]) < off then return 0 end
  redis.call('SETRANGE', KEYS[1], off, ARGV[2])
end
return 1
`)
	// createScript writes meta and the requests in one step (both carry the {id}
	// tag): either both exist with their TTL, or neither does. The meta has no
	// 'accepted' field yet: until confirmScript sets it, no replica can claim the
	// batch, so a submit whose outcome is unknown can never run.
	//
	// An existing id is refused (0), in the same step as the check, unless its
	// batch ended without ever being accepted (discarded: no lease or started
	// item, so it never ran) and has the same request hash; that one is
	// replaced. An id whose meta is gone but whose 'used' mark is not is refused
	// (-1). So an id derived from an idempotency key names at most one batch
	// that can run.
	createScript = redis.NewScript(`
local exists = redis.call('EXISTS', KEYS[1]) == 1
if exists then
  if redis.call('HEXISTS', KEYS[1], 'accepted') == 1 then return 0 end
  if redis.call('HEXISTS', KEYS[1], 'completed_ns') == 0 then return 0 end
  if redis.call('HGET', KEYS[1], 'request_hash') ~= ARGV[8] then return 0 end
elseif redis.call('EXISTS', KEYS[3]) == 1 then
  return -1
end
if KEYS[4] and redis.call('STRLEN', KEYS[4]) ~= tonumber(ARGV[6]) then return -2 end
if exists then redis.call('DEL', KEYS[1]) end
redis.call('HSET', KEYS[1], 'owner', ARGV[1], 'status', ARGV[2], 'total', ARGV[3], 'max_conc', ARGV[4],
  'created_ns', ARGV[5], 'cancel', '0', 'fence', 0, 'request_hash', ARGV[8], 'key_id', ARGV[9], 'caller', ARGV[10],
  'key_print', ARGV[11])
redis.call('PEXPIREAT', KEYS[1], ARGV[7])
if KEYS[4] then
  redis.call('RENAME', KEYS[4], KEYS[2])
else
  redis.call('SET', KEYS[2], ARGV[6])
end
redis.call('PEXPIREAT', KEYS[2], ARGV[7])
redis.call('SET', KEYS[3], '1')
redis.call('PEXPIREAT', KEYS[3], ARGV[7])
return 1
`)
	// confirmScript accepts a created batch. Idempotent; refuses a missing or
	// discarded batch (-1), so a confirm cannot revive a discarded one.
	confirmScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return -1 end
if redis.call('HEXISTS', KEYS[1], 'accepted') == 1 then return 1 end
if redis.call('HEXISTS', KEYS[1], 'completed_ns') == 1 then return -1 end
redis.call('HSET', KEYS[1], 'accepted', '1')
return 1
`)
	// discardScript ends a batch that was never accepted, in the same step as the
	// check, so a batch that may have run is never reported discarded. It refuses
	// (-1) an accepted or ended batch, or one with a lease or a started item; it
	// returns 1 only when it ended a never-accepted batch now, and 0 when the
	// batch does not exist. confirmScript then refuses the discarded batch.
	discardScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
if redis.call('HEXISTS', KEYS[1], 'accepted') == 1 then return -1 end
if redis.call('HEXISTS', KEYS[1], 'completed_ns') == 1 then return -1 end
if redis.call('EXISTS', KEYS[3]) == 1 then return -1 end
if redis.call('EXISTS', KEYS[4]) == 1 then return -1 end
redis.call('HSET', KEYS[1], 'status', 'cancelled', 'cancel', '1', 'completed_ns', ARGV[1], 'kept_ms', ARGV[2])
redis.call('DEL', KEYS[2])
redis.call('PEXPIRE', KEYS[1], ARGV[2])
return 1
`)
	renewScript = redis.NewScript(`
if redis.call('GET', KEYS[1]) ~= ARGV[1] .. ':' .. ARGV[2] then return 0 end
local created = redis.call('HGET', KEYS[2], 'created_ns')
if not created then return 0 end
-- Drop sub-millisecond digits before converting to a Lua number: Unix nanos
-- are too large for it to represent exactly.
local deadline = tonumber(string.sub(created, 1, -7)) + tonumber(ARGV[4])
for i = 2, #KEYS do
  redis.call('PEXPIREAT', KEYS[i], deadline)
end
local remaining = redis.call('PTTL', KEYS[2])
if remaining <= 0 then
  redis.call('DEL', KEYS[1])
  return 0
end
redis.call('PEXPIRE', KEYS[1], math.min(remaining, tonumber(ARGV[3])))
return 1
`)
	releaseScript = redis.NewScript(`
if redis.call('GET', KEYS[1]) == ARGV[1] .. ':' .. ARGV[2] then
  return redis.call('DEL', KEYS[1])
end
return 0
`)
	markStartedScript = redis.NewScript(`
if redis.call('GET', KEYS[1]) ~= ARGV[1] .. ':' .. ARGV[2] then return -1 end
local remaining = redis.call('PTTL', KEYS[3])
if remaining <= 0 then return -1 end
if redis.call('HGET', KEYS[3], 'cancel') == '1' then return -2 end
if redis.call('HSETNX', KEYS[2], ARGV[3], ARGV[2]) == 0 then return 0 end
redis.call('PEXPIRE', KEYS[2], math.min(remaining, tonumber(ARGV[4])))
return 1
`)
	setResultScript = redis.NewScript(CheckResultLua + `
if redis.call('GET', KEYS[1]) ~= ARGV[1] .. ':' .. ARGV[2] then return -1 end
local remaining = redis.call('PTTL', KEYS[3])
if remaining <= 0 then return -1 end
if redis.call('HEXISTS', KEYS[2], ARGV[3]) == 1 then return 0 end
if not complete(KEYS[4], ARGV[4]) then return -2 end
local written = redis.call('HSETNX', KEYS[2], ARGV[3], ARGV[4])
if written == 1 and ARGV[6] ~= '' then
  redis.call('HINCRBY', KEYS[3], ARGV[6], 1)
end
redis.call('PEXPIRE', KEYS[2], math.min(remaining, tonumber(ARGV[5])))
redis.call('PEXPIRE', KEYS[4], math.min(remaining, tonumber(ARGV[5])))
return written
`)
	cancelScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
if redis.call('HEXISTS', KEYS[1], 'completed_ns') == 1 then return 1 end
redis.call('HSET', KEYS[1], 'cancel', '1')
if redis.call('HGET', KEYS[1], 'status') == 'processing' then
  redis.call('HSET', KEYS[1], 'status', 'cancelled')
end
return 1
`)
	finishScript = redis.NewScript(`
if redis.call('GET', KEYS[2]) ~= ARGV[1] .. ':' .. ARGV[2] then return 0 end
if redis.call('EXISTS', KEYS[1]) == 0 then
  redis.call('DEL', KEYS[2])
  return -1
end
if redis.call('HGET', KEYS[1], 'status') == 'processing' then
  redis.call('HSET', KEYS[1], 'status', 'completed')
end
redis.call('HSET', KEYS[1], 'completed_ns', ARGV[3], 'kept_ms', ARGV[4])
redis.call('DEL', KEYS[3])
redis.call('PEXPIRE', KEYS[1], ARGV[4])
redis.call('PEXPIRE', KEYS[4], ARGV[4])
redis.call('PEXPIRE', KEYS[5], ARGV[4])
redis.call('PEXPIRE', KEYS[6], ARGV[4])
redis.call('DEL', KEYS[2])
return 1
`)
)

// The decode errors are constant text: a JSON error can quote part of the
// document, and these documents are prompts and results.
var (
	errUploadIncomplete = errors.New("batch store: incomplete upload")
	errDecodeRequests   = errors.New("batch store: stored requests could not be decoded")
	errDecodeResult     = errors.New("batch store: a stored result could not be decoded")
	errEncode           = errors.New("batch store: a value could not be encoded")
)

func decodeRequests(body string) ([]*models.ChatCompletionRequest, error) {
	var requests []*models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(body), &requests); err != nil {
		return nil, errDecodeRequests
	}
	return requests, nil
}

func (s *RedisStore) Create(ctx context.Context, m Meta, requests []*models.ChatCompletionRequest, maxAge time.Duration) error {
	body, err := json.Marshal(requests)
	if err != nil {
		return errEncode
	}
	var created int64
	err = s.do("create", func(rdb redis.UniversalClient) error {
		keys := []string{s.key(m.ID, "meta"), s.key(m.ID, "req"), s.key(m.ID, "used")}
		deadline := m.CreatedAt.Add(maxAge)
		limit := RedisBodyLimit(keys, keys[1], m.Owner, m.Status, m.RequestHash, m.KeyID, m.CallerKind, m.KeyPrint)
		if limit <= 0 {
			return errEncode
		}
		var payload any = body
		if len(body) > limit {
			stage := keys[1] + ":upload:" + rand.Text()
			keys = append(keys, stage)
			ttl := min(time.Minute, time.Until(deadline)).Milliseconds()
			if ttl <= 0 {
				return errUploadIncomplete
			}
			for off := 0; off < len(body); off += limit {
				part := body[off:min(off+limit, len(body))]
				ok, err := requestPieceScript.Run(ctx, rdb, []string{stage}, off, part, ttl).Int64()
				if err != nil {
					return err
				}
				if ok != 1 {
					return errUploadIncomplete
				}
			}
			payload = len(body)
		}
		var err error
		created, err = createScript.Run(ctx, rdb, keys,
			m.Owner, m.Status, m.Total, m.MaxConc, m.CreatedAt.UnixNano(), payload,
			deadline.UnixMilli(), m.RequestHash, m.KeyID, m.CallerKind, m.KeyPrint).Int64()
		if len(keys) == 4 && created != 1 {
			_ = rdb.Del(ctx, keys[3]).Err()
		}
		if created == -2 {
			return errUploadIncomplete
		}
		return err
	})
	if err != nil {
		return err
	}
	switch created {
	case 1:
		return nil
	case -1:
		return ErrBatchIDUsed
	}
	return ErrBatchExists
}

// Register adds the batch to the list the reaper takes over from. It is separate
// from Create on purpose: a batch whose creation was not confirmed is never listed.
func (s *RedisStore) Register(ctx context.Context, id string, maxAge time.Duration) error {
	return s.do("register", func(rdb redis.UniversalClient) error {
		_, err := rdb.Pipelined(ctx, func(p redis.Pipeliner) error {
			p.SAdd(ctx, s.pendingKey(), id)
			p.PExpire(ctx, s.pendingKey(), 2*maxAge) // refreshed by registrations and heartbeats
			return nil
		})
		return err
	})
}

// Confirm accepts a created batch so it can be claimed and run, and records
// it in the listing indexes. confirmScript is idempotent, so retries after a
// transient index write error safely complete indexing.
func (s *RedisStore) Confirm(ctx context.Context, id string) error {
	var res int64
	err := s.do("confirm", func(rdb redis.UniversalClient) error {
		var err error
		metaKey := s.key(id, "meta")
		res, err = confirmScript.Run(ctx, rdb, []string{metaKey}).Int64()
		if err != nil || res != 1 {
			return err
		}
		owner, err := rdb.HGet(ctx, metaKey, "owner").Result()
		if err != nil && !errors.Is(err, redis.Nil) {
			return err
		}
		pttl, err := rdb.PTTL(ctx, metaKey).Result()
		if err != nil {
			return err
		}
		minTTL := 2 * pttl
		if minTTL <= 0 {
			minTTL = 2 * defaultBatchMaxAge
		}
		return s.indexBatch(ctx, rdb, id, owner, minTTL)
	})
	if err != nil {
		return err
	}
	if res != 1 {
		return ErrNotFound
	}
	return nil
}

func (s *RedisStore) indexBatch(ctx context.Context, rdb redis.UniversalClient, id, owner string, minTTL time.Duration) error {
	keys := []string{s.indexAllKey()}
	if owner != "" {
		keys = append(keys, s.indexOwnerKey(owner))
	}
	if _, err := rdb.Pipelined(ctx, func(p redis.Pipeliner) error {
		for _, k := range keys {
			p.SAdd(ctx, k, id)
		}
		return nil
	}); err != nil {
		return err
	}
	for _, k := range keys {
		extendIndexTTL(ctx, rdb, k, minTTL)
	}
	return nil
}

func extendIndexTTL(ctx context.Context, rdb redis.UniversalClient, key string, minTTL time.Duration) {
	if minTTL <= 0 {
		return
	}
	pttl, err := rdb.PTTL(ctx, key).Result()
	if err != nil {
		return
	}
	// pttl == -1 means key exists with no expiry; only extend when missing expiry or shorter than minTTL.
	if pttl < 0 || pttl < minTTL {
		_ = rdb.PExpire(ctx, key, minTTL).Err()
	}
}

// Discard ends a batch that was never accepted; see SharedStore.Discard.
func (s *RedisStore) Discard(ctx context.Context, id string, at time.Time, retention time.Duration) error {
	var res int64
	err := s.do("discard", func(rdb redis.UniversalClient) error {
		var err error
		keys := []string{s.key(id, "meta"), s.key(id, "req"), s.key(id, "lease"), s.key(id, "started")}
		res, err = discardScript.Run(ctx, rdb, keys, at.UnixNano(), retention.Milliseconds()).Int64()
		return err
	})
	if err != nil {
		return err
	}
	switch {
	case res == 0:
		return ErrNotFound
	case res < 0:
		// Left listed: an accepted batch must stay where the reaper finds it.
		return ErrNotDiscarded
	}
	// The batch is ended; unlisting it is cleanup only (the reaper also drops an
	// ended batch from its list), so a failure here does not undo the discard.
	_ = s.do("discard", func(rdb redis.UniversalClient) error { return rdb.SRem(ctx, s.pendingKey(), id).Err() })
	return nil
}

func (s *RedisStore) Meta(ctx context.Context, id string) (*Meta, error) {
	var fields map[string]string
	err := s.do("meta", func(rdb redis.UniversalClient) error {
		var err error
		fields, err = rdb.HGetAll(ctx, s.key(id, "meta")).Result()
		return err
	})
	if err != nil {
		return nil, err
	}
	if len(fields) == 0 {
		return nil, ErrNotFound
	}
	m := &Meta{ID: id, Owner: fields["owner"], Status: fields["status"], CancelRequested: fields["cancel"] == "1", Accepted: fields["accepted"] == "1", RequestHash: fields["request_hash"], KeyID: fields["key_id"], CallerKind: fields["caller"], KeyPrint: fields["key_print"], Counts: listRowFromMetaFields(id, fields).Counts}
	m.Total, _ = strconv.Atoi(fields["total"])
	m.MaxConc, _ = strconv.Atoi(fields["max_conc"])
	if ns, err := strconv.ParseInt(fields["created_ns"], 10, 64); err == nil {
		m.CreatedAt = time.Unix(0, ns)
	}
	if ns, err := strconv.ParseInt(fields["completed_ns"], 10, 64); err == nil {
		t := time.Unix(0, ns)
		m.CompletedAt, m.ExpiresAt = &t, expiryOf(t, fields)
	}
	return m, nil
}

func (s *RedisStore) Results(ctx context.Context, id string, from, total int) (results map[int][]byte, next int, err error) {
	err = s.do("results", func(rdb redis.UniversalClient) error {
		var err error
		results, next, err = ReadResults(ctx, rdb, s.key(id, "meta"), s.key(id, "res"), from, total)
		return err
	})
	return results, next, err
}

func (s *RedisStore) Started(ctx context.Context, id string) (map[int]bool, error) {
	var fields map[string]string
	err := s.do("started", func(rdb redis.UniversalClient) error {
		var err error
		fields, err = rdb.HGetAll(ctx, s.key(id, "started")).Result()
		return err
	})
	if err != nil {
		return nil, err
	}
	out := make(map[int]bool, len(fields))
	for k := range fields {
		if idx, err := strconv.Atoi(k); err == nil {
			out[idx] = true
		}
	}
	return out, nil
}

// Requests are immutable for one creation. Check its identity and the
// string length together with each range, including for existing records.
var requestRangeScript = redis.NewScript(`
local n = redis.call('STRLEN', KEYS[1])
if n == 0 then return false end
local created = redis.call('HGET', KEYS[2], 'created_ns') or ''
return {created, n, redis.call('GETRANGE', KEYS[1], ARGV[1], ARGV[2])}
`)

func (s *RedisStore) Requests(ctx context.Context, id string) ([]*models.ChatCompletionRequest, error) {
	var body strings.Builder
	var created string
	var size int
	missing := false
	err := s.do("requests", func(rdb redis.UniversalClient) error {
		keys := []string{s.key(id, "req"), s.key(id, "meta")}
		for {
			off := body.Len()
			reply, err := requestRangeScript.Run(ctx, rdb, keys, off, off+RedisBodyBytes-1).Slice()
			if errors.Is(err, redis.Nil) {
				missing = true
				return nil
			}
			if err != nil {
				return err
			}
			if off == 0 {
				created, size = reply[0].(string), int(reply[1].(int64))
			}
			part := reply[2].(string)
			if created != reply[0] || int64(size) != reply[1] || len(part) != min(RedisBodyBytes, size-off) {
				return errDecodeRequests
			}
			body.WriteString(part)
			if body.Len() == size {
				return nil
			}
		}
	})
	if err != nil {
		return nil, err
	}
	if missing {
		return nil, ErrNotFound
	}
	return decodeRequests(body.String())
}

func (s *RedisStore) Claim(ctx context.Context, id, owner string, ttl time.Duration) (Lease, error) {
	var res int64
	err := s.do("claim", func(rdb redis.UniversalClient) error {
		var err error
		res, err = claimScript.Run(ctx, rdb, []string{s.key(id, "meta"), s.key(id, "lease")}, owner, ttl.Milliseconds()).Int64()
		return err
	})
	if err != nil {
		return Lease{}, err
	}
	switch {
	case res == 0:
		return Lease{}, ErrNotFound
	case res < 0:
		return Lease{}, ErrLeaseHeld
	}
	return Lease{ID: id, Owner: owner, Fence: res}, nil
}

func (s *RedisStore) Renew(ctx context.Context, l Lease, ttl, maxAge time.Duration) error {
	var res int64
	err := s.do("renew", func(rdb redis.UniversalClient) error {
		var err error
		res, err = renewScript.Run(ctx, rdb,
			[]string{s.key(l.ID, "lease"), s.key(l.ID, "meta"), s.key(l.ID, "req"), s.key(l.ID, "started"), s.key(l.ID, "res"), s.key(l.ID, "res:parts")},
			l.Owner, l.Fence, ttl.Milliseconds(), maxAge.Milliseconds()).Int64()
		if err != nil || res != 1 {
			return err
		}
		// The index is shared across batches (a different Redis Cluster slot).
		// A batch near its own expiry must not shorten other batches' discovery window.
		if err := rdb.PExpire(ctx, s.pendingKey(), 2*maxAge).Err(); err != nil {
			return err
		}
		extendIndexTTL(ctx, rdb, s.indexAllKey(), 2*maxAge)
		return nil
	})
	if err != nil {
		return err
	}
	if res != 1 {
		return ErrLeaseLost
	}
	return nil
}

func (s *RedisStore) Release(ctx context.Context, l Lease) error {
	return s.do("release", func(rdb redis.UniversalClient) error {
		return releaseScript.Run(ctx, rdb, []string{s.key(l.ID, "lease")}, l.Owner, l.Fence).Err()
	})
}

func (s *RedisStore) Unleased(ctx context.Context) ([]string, error) {
	var ids []string
	err := s.do("unleased", func(rdb redis.UniversalClient) error {
		var err error
		ids, err = rdb.SMembers(ctx, s.pendingKey()).Result()
		return err
	})
	if err != nil {
		return nil, err
	}
	var out []string
	for _, id := range ids {
		var leased, exists, done, accepted int64
		err := s.do("unleased", func(rdb redis.UniversalClient) error {
			pipe, err := rdb.Pipelined(ctx, func(p redis.Pipeliner) error {
				p.Exists(ctx, s.key(id, "lease"))
				p.Exists(ctx, s.key(id, "meta"))
				p.HExists(ctx, s.key(id, "meta"), "completed_ns")
				p.HExists(ctx, s.key(id, "meta"), "accepted")
				return nil
			})
			if err != nil {
				return err
			}
			leased = pipe[0].(*redis.IntCmd).Val()
			exists = pipe[1].(*redis.IntCmd).Val()
			if pipe[2].(*redis.BoolCmd).Val() {
				done = 1
			}
			if pipe[3].(*redis.BoolCmd).Val() {
				accepted = 1
			}
			return nil
		})
		if err != nil {
			// One id that cannot be checked now must not stop the others from
			// being taken over; it is looked at again on the next pass.
			continue
		}
		if exists == 0 || done == 1 {
			// Expired or finished: drop it from the reaper's list.
			_ = s.do("unleased", func(rdb redis.UniversalClient) error { return rdb.SRem(ctx, s.pendingKey(), id).Err() })
			continue
		}
		if accepted == 0 {
			// Not confirmed to its submitter (yet, or ever): never run. Left
			// listed; it is dropped above once it is discarded or its keys expire.
			continue
		}
		if leased == 0 {
			out = append(out, id)
		}
	}
	return out, nil
}

func (s *RedisStore) MarkStarted(ctx context.Context, l Lease, idx int, maxAge time.Duration) (bool, error) {
	var res int64
	err := s.do("mark started", func(rdb redis.UniversalClient) error {
		var err error
		res, err = markStartedScript.Run(ctx, rdb, []string{s.key(l.ID, "lease"), s.key(l.ID, "started"), s.key(l.ID, "meta")}, l.Owner, l.Fence, idx, maxAge.Milliseconds()).Int64()
		return err
	})
	if err != nil {
		return false, err
	}
	switch res {
	case -1:
		return false, ErrLeaseLost
	case -2:
		return false, ErrCancelled
	}
	return res == 1, nil
}

func (s *RedisStore) SetResult(ctx context.Context, l Lease, idx int, r *Result, maxAge time.Duration) error {
	body, err := json.Marshal(r)
	if err != nil {
		return errEncode
	}
	countField := ""
	if r != nil {
		switch r.Status {
		case "success":
			countField = "count_completed"
		case "error":
			countField = "count_failed"
		case "cancelled":
			countField = "count_cancelled"
		}
	}
	var res int64
	err = s.do("set result", func(rdb redis.UniversalClient) error {
		keys := []string{s.key(l.ID, "lease"), s.key(l.ID, "res"), s.key(l.ID, "meta"), s.key(l.ID, "res:parts")}
		owner := l.Owner + ":" + strconv.FormatInt(l.Fence, 10)
		value, err := StageResult(ctx, rdb, keys[2], keys[0], keys[1], owner, true, body, RedisBodyLimit(keys, owner))
		if errors.Is(err, ErrLeaseLost) {
			res = -1
			return nil
		}
		if err != nil {
			return err
		}
		res, err = setResultScript.Run(ctx, rdb, keys, l.Owner, l.Fence, idx, value, maxAge.Milliseconds(), countField).Int64()
		if res == -2 {
			return errUploadIncomplete
		}
		return err
	})
	if err != nil {
		return err
	}
	if res < 0 {
		return ErrLeaseLost
	}
	return nil
}

func (s *RedisStore) Cancel(ctx context.Context, id string) (*Meta, error) {
	var found int64
	err := s.do("cancel", func(rdb redis.UniversalClient) error {
		var err error
		found, err = cancelScript.Run(ctx, rdb, []string{s.key(id, "meta")}).Int64()
		return err
	})
	if err != nil {
		return nil, err
	}
	if found == 0 {
		return nil, ErrNotFound
	}
	return s.Meta(ctx, id)
}

func (s *RedisStore) Finish(ctx context.Context, l Lease, at time.Time, retention time.Duration) error {
	var res int64
	err := s.do("finish", func(rdb redis.UniversalClient) error {
		var err error
		res, err = finishScript.Run(ctx, rdb, []string{s.key(l.ID, "meta"), s.key(l.ID, "lease"), s.key(l.ID, "req"), s.key(l.ID, "res"), s.key(l.ID, "started"), s.key(l.ID, "res:parts")},
			l.Owner, l.Fence, at.UnixNano(), retention.Milliseconds()).Int64()
		return err
	})
	if err != nil {
		return err
	}
	if res == -1 {
		// The batch's state expired mid-run; nothing is left to finish.
		_ = s.do("finish", func(rdb redis.UniversalClient) error { return rdb.SRem(ctx, s.pendingKey(), l.ID).Err() })
		return ErrNotFound
	}
	if res != 1 {
		return ErrLeaseLost
	}
	return s.do("finish", func(rdb redis.UniversalClient) error {
		if err := rdb.SRem(ctx, s.pendingKey(), l.ID).Err(); err != nil {
			return err
		}
		if retention > 0 {
			extendIndexTTL(ctx, rdb, s.indexAllKey(), retention)
			if owner, err := rdb.HGet(ctx, s.key(l.ID, "meta"), "owner").Result(); err == nil && owner != "" {
				extendIndexTTL(ctx, rdb, s.indexOwnerKey(owner), retention)
			}
		}
		return nil
	})
}

// List returns metadata rows for accepted batches in the store: for owner when
// non-empty, or across every owner when owner is "". Expired and discarded
// unaccepted batch IDs are pruned from the index lazily.
func (s *RedisStore) List(ctx context.Context, owner string) ([]ListRow, error) {
	indexKey := s.indexAllKey()
	if owner != "" {
		indexKey = s.indexOwnerKey(owner)
	}
	var out []ListRow
	err := s.do("list", func(rdb redis.UniversalClient) error {
		ids, err := rdb.SMembers(ctx, indexKey).Result()
		if err != nil || len(ids) == 0 {
			return err
		}
		cmds := make([]*redis.MapStringStringCmd, len(ids))
		if _, err := rdb.Pipelined(ctx, func(p redis.Pipeliner) error {
			for i, id := range ids {
				cmds[i] = p.HGetAll(ctx, s.key(id, "meta"))
			}
			return nil
		}); err != nil {
			return err
		}
		var stale []any
		for i, id := range ids {
			fields, err := cmds[i].Result()
			if err != nil {
				return err
			}
			if len(fields) == 0 {
				stale = append(stale, id)
				continue
			}
			if fields["accepted"] != "1" {
				if fields["completed_ns"] != "" {
					stale = append(stale, id)
				}
				continue
			}
			if owner != "" && fields["owner"] != owner {
				continue
			}
			row := listRowFromMetaFields(id, fields)
			_, hasComp := fields["count_completed"]
			_, hasFail := fields["count_failed"]
			_, hasCanc := fields["count_cancelled"]
			if !hasComp && !hasFail && !hasCanc && row.Total > 0 {
				// Read older batches without counters in the same bounded pages.
				for from := 0; from < row.Total; {
					page, next, err := ReadResults(ctx, rdb, s.key(id, "meta"), s.key(id, "res"), from, row.Total)
					if err != nil {
						return err
					}
					from = next
					for _, raw := range page {
						var st struct {
							Status string `json:"status"`
						}
						if json.Unmarshal(raw, &st) == nil {
							switch st.Status {
							case "success":
								row.Counts.Completed++
							case "error":
								row.Counts.Failed++
							case "cancelled":
								row.Counts.Cancelled++
							}
						}
					}
				}
			}
			if row.Status == "completed" && row.Total > 0 && row.Counts.Failed == row.Total {
				row.Status = "failed"
			}
			out = append(out, row)
		}
		if len(stale) > 0 {
			_ = rdb.SRem(ctx, indexKey, stale...).Err()
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	sort.Slice(out, func(i, j int) bool { return out[i].ID < out[j].ID })
	return out, nil
}

func listRowFromMetaFields(id string, fields map[string]string) ListRow {
	row := ListRow{
		ID:     id,
		Status: fields["status"],
		OrgID:  fields["owner"],
		KeyID:  fields["key_id"],

		keyPrint: fields["key_print"],
	}
	row.Total, _ = strconv.Atoi(fields["total"])
	row.Counts.Completed, _ = strconv.Atoi(fields["count_completed"])
	row.Counts.Failed, _ = strconv.Atoi(fields["count_failed"])
	row.Counts.Cancelled, _ = strconv.Atoi(fields["count_cancelled"])
	if ns, err := strconv.ParseInt(fields["created_ns"], 10, 64); err == nil {
		row.CreatedAt = time.Unix(0, ns)
	}
	if ns, err := strconv.ParseInt(fields["completed_ns"], 10, 64); err == nil {
		t := time.Unix(0, ns)
		row.CompletedAt, row.ExpiresAt = &t, expiryOf(t, fields)
	}
	return row
}

// expiryOf is until when a batch that ended at ended is kept, nil for one
// that ended on a version that did not record it.
func expiryOf(ended time.Time, fields map[string]string) *time.Time {
	ms, err := strconv.ParseInt(fields["kept_ms"], 10, 64)
	if err != nil {
		return nil
	}
	at := ended.Add(time.Duration(ms) * time.Millisecond).UTC()
	return &at
}
