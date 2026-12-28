package redisstate

import (
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/batch"
)

// DefaultBatchMaxCallBytes bounds one batch transfer, including results.
const DefaultBatchMaxCallBytes = batch.RedisCallBytes

// ErrBatchPayloadTooLarge is returned when a batch record exceeds the store's
// per-call payload limit. Nothing is sent to Redis.
var ErrBatchPayloadTooLarge = errors.New("batch payload exceeds the maximum single-call size")

// BatchStore keeps batches in Redis, so every replica of a cluster gets,
// lists and cancels a batch another one runs (batch.SharedStore). Under
// prefix, a batch id keys its record (<id>), its item results by index
// (<id>:results), its owner's lease (<id>:lease) and a cancel request
// (<id>:cancel); org:<org> is the set of an org's batch ids and all the set
// of every batch id. Each write keeps what it touches for its ttl, and the
// two sets for at least that long: other batches in them may have been
// written with a longer one. An unavailable Redis (or an open circuit) is an
// error, so no batch starts that other replicas cannot see, and no lookup
// answers not found for a batch it could not read.
type BatchStore struct {
	client       *Client
	prefix       string
	maxCallBytes int
}

// NewBatchStore keeps batches under prefix with DefaultBatchMaxCallBytes.
func NewBatchStore(client *Client, prefix string) *BatchStore {
	return NewBatchStoreWithMaxCallBytes(client, prefix, DefaultBatchMaxCallBytes)
}

// NewBatchStoreWithMaxCallBytes can lower the per-call payload budget.
// The default transfer bound also applies when no smaller limit is set.
func NewBatchStoreWithMaxCallBytes(client *Client, prefix string, maxCallBytes int) *BatchStore {
	if maxCallBytes <= 0 || maxCallBytes > batch.RedisBodyBytes {
		maxCallBytes = batch.RedisBodyBytes
	}
	return &BatchStore{client: client, prefix: prefix, maxCallBytes: maxCallBytes}
}

var _ batch.SharedStore = (*BatchStore)(nil)

func (s *BatchStore) recordKey(id string) string  { return s.prefix + id }
func (s *BatchStore) resultsKey(id string) string { return s.prefix + id + ":results" }
func (s *BatchStore) leaseKey(id string) string   { return s.prefix + id + ":lease" }
func (s *BatchStore) cancelKey(id string) string  { return s.prefix + id + ":cancel" }
func (s *BatchStore) orgKey(orgID string) string  { return s.prefix + "org:" + orgID }
func (s *BatchStore) allKey() string              { return s.prefix + "all" }

// Create writes a new batch's record, its owner's lease and its listing
// entries in one transaction.
func (s *BatchStore) Create(ctx context.Context, id, orgID, owner string, record []byte, lease, ttl time.Duration) error {
	keys := []string{s.recordKey(id), s.leaseKey(id), s.orgKey(orgID), s.allKey()}
	if len(record) > min(s.maxCallBytes, batch.RedisBodyLimit(keys, keys[2], keys[3], owner, id, id)) {
		return ErrBatchPayloadTooLarge
	}
	return s.client.Do(func(rdb redis.UniversalClient) error {
		_, err := rdb.TxPipelined(ctx, func(p redis.Pipeliner) error {
			p.Set(ctx, s.recordKey(id), record, ttl)
			p.Set(ctx, s.leaseKey(id), owner, lease)
			p.SAdd(ctx, s.orgKey(orgID), id)
			p.SAdd(ctx, s.allKey(), id)
			s.keepSets(ctx, p, orgID, ttl)
			return nil
		})
		return err
	})
}

// keepSetsScript lengthens the time the sets KEYS are kept to ARGV[1] ms. It
// never shortens it.
var keepSetsScript = redis.NewScript(`
for _, key in ipairs(KEYS) do
  if redis.call('PTTL', key) < tonumber(ARGV[1]) then
    redis.call('PEXPIRE', key, ARGV[1])
  end
end
return 1
`)

// keepSets keeps the set of orgID's batch ids and the set of all of them for
// at least ttl.
func (s *BatchStore) keepSets(ctx context.Context, p redis.Pipeliner, orgID string, ttl time.Duration) {
	keepSetsScript.Eval(ctx, p, []string{s.orgKey(orgID), s.allKey()}, ttl.Milliseconds())
}

// A write with more results than fit beside the records collects them in
// a private hash. An interrupted upload expires without publishing any index.
var stageResultsScript = redis.NewScript(`
local ttl = redis.call('PTTL', KEYS[1])
if ttl <= 0 then return 0 end
local owner = redis.call('GET', KEYS[2])
if owner and owner ~= ARGV[1] then return 0 end
for i = 2, #ARGV, 2 do
  redis.call('HSET', KEYS[3], ARGV[i], ARGV[i+1])
end
redis.call('PEXPIRE', KEYS[3], math.min(ttl, 60000))
return 1
`)

// Publish all indexes and the record under the same lease check. KEYS are
// record, results, lease, cancel, org set, all set, parts and optional stage.
// ARGV holds owner, ttl, final, status, record, lost record, total, result
// count and any inline pairs. Validate the whole upload ahead of any write.
var batchSaveScript = redis.NewScript(batch.CheckResultLua + `
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
local lease = redis.call('GET', KEYS[3])
if lease and lease ~= ARGV[1] then return 0 end
if KEYS[8] then
  if redis.call('HLEN', KEYS[8]) ~= tonumber(ARGV[8]) then return -1 end
  local indexes = redis.call('HKEYS', KEYS[8])
  for _, index in ipairs(indexes) do
    if not complete(KEYS[7], redis.call('HGET', KEYS[8], index)) then return -1 end
  end
  for _, index in ipairs(indexes) do
    redis.call('HSET', KEYS[2], index, redis.call('HGET', KEYS[8], index))
  end
  redis.call('DEL', KEYS[8])
else
  for i = 9, #ARGV, 2 do
    if not complete(KEYS[7], ARGV[i+1]) then return -1 end
  end
  for i = 9, #ARGV, 2 do
    redis.call('HSET', KEYS[2], ARGV[i], ARGV[i+1])
  end
end
if ARGV[3] == '1' then
  local missing = {}
  for i = 0, ARGV[7] - 1 do
    -- A progress write may have published a reference earlier. Only fetch
    -- fields small enough to be references when checking their pieces.
    local n = redis.call('HSTRLEN', KEYS[2], i)
    if n == 0 or (n <= 128 and not complete(KEYS[7], redis.call('HGET', KEYS[2], i))) then
      missing[#missing + 1] = i
    end
  end
  if #missing > 0 then
    redis.call('PEXPIRE', KEYS[2], ARGV[2])
    redis.call('PEXPIRE', KEYS[7], ARGV[2])
    return missing
  end
end
local record = ARGV[5]
local kept = 1
if not lease then
  local status = cjson.decode(redis.call('GET', KEYS[1]))['status']
  if status == 'processing' then
    record = ARGV[6]
    if ARGV[4] ~= 'failed' then
      kept = 0
    end
  elseif status ~= ARGV[4] then
    record = false
    kept = 0
  end
end
if record then
  redis.call('SET', KEYS[1], record, 'PX', ARGV[2])
end
redis.call('PEXPIRE', KEYS[2], ARGV[2])
redis.call('PEXPIRE', KEYS[7], ARGV[2])
for i = 5, 6 do
  if redis.call('PTTL', KEYS[i]) < tonumber(ARGV[2]) then
    redis.call('PEXPIRE', KEYS[i], ARGV[2])
  end
end
if ARGV[3] == '1' then
  redis.call('DEL', KEYS[3], KEYS[4])
end
return kept
`)

// Save includes both records and every result in the payload budget.
// The usual small write still needs just one call.
func (s *BatchStore) Save(ctx context.Context, w batch.Write) (bool, error) {
	const pairOverhead = 48 // decimal index and bulk string framing
	keys := []string{s.recordKey(w.ID), s.resultsKey(w.ID), s.leaseKey(w.ID), s.cancelKey(w.ID), s.orgKey(w.OrgID), s.allKey(), s.resultsKey(w.ID) + ":parts"}
	limit := min(s.maxCallBytes, batch.RedisBodyLimit(keys, keys[1], w.Owner, w.Status))
	records := len(w.Record) + len(w.Lost)
	if records > limit || len(w.Results) > 0 && limit < pairOverhead+128 {
		return false, ErrBatchPayloadTooLarge
	}
	var answer any
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		args := []any{w.Owner, w.TTL.Milliseconds(), w.Final, w.Status, w.Record, w.Lost, w.Total, len(w.Results)}
		var stage string
		var pairs []any
		size := 0
		flush := func() error {
			if stage == "" {
				stage = keys[1] + ":upload:" + rand.Text()
				keys = append(keys, stage)
			}
			ok, err := stageResultsScript.Run(ctx, rdb, []string{keys[0], keys[2], stage}, append([]any{w.Owner}, pairs...)...).Int64()
			if err != nil {
				return err
			}
			if ok == 0 {
				return batch.ErrLeaseLost
			}
			pairs, size = nil, 0
			return nil
		}
		for index, body := range w.Results {
			value, err := batch.StageResult(ctx, rdb, keys[0], keys[2], keys[1], w.Owner, false, body, limit-pairOverhead)
			if err != nil {
				return err
			}
			n := pairOverhead + len(value)
			if size+n > limit {
				if err := flush(); err != nil {
					return err
				}
			}
			pairs = append(pairs, index, value)
			size += n
		}
		if stage != "" || records+size > limit {
			if err := flush(); err != nil {
				return err
			}
		}
		var err error
		answer, err = batchSaveScript.Run(ctx, rdb, keys, append(args, pairs...)...).Result()
		if answer == int64(-1) {
			return errors.New("batch result upload incomplete")
		}
		return err
	})
	if errors.Is(err, batch.ErrLeaseLost) {
		return false, nil
	}
	if items, ok := answer.([]any); ok {
		missing := make(batch.MissingResults, len(items))
		for i, item := range items {
			index, _ := item.(int64)
			missing[i] = int(index)
		}
		return false, missing
	}
	if isRedisReply(err) {
		err = fmt.Errorf("%w: %w", batch.ErrRefused, err)
	}
	return answer == int64(1), err
}

// Compare and extend in one operation. A different owner keeps its lease.
var batchRenewScript = redis.NewScript(`
local held = 0
local lease = redis.call('GET', KEYS[1])
if lease == ARGV[1] then
  held = redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
if not lease or lease == ARGV[1] then
  for i = 3, 5 do redis.call('PEXPIRE', KEYS[i], ARGV[3]) end
  for i = 6, 7 do
    if redis.call('PTTL', KEYS[i]) < tonumber(ARGV[3]) then
      redis.call('PEXPIRE', KEYS[i], ARGV[3])
    end
  end
end
return {held, redis.call('EXISTS', KEYS[2])}
`)

// Renew keeps the record, results and pieces together. Lease maintenance
// still runs while the state circuit is open and never resets that circuit.
func (s *BatchStore) Renew(ctx context.Context, id, orgID, owner string, lease, ttl time.Duration) (held, cancel bool, err error) {
	keys := []string{s.leaseKey(id), s.cancelKey(id), s.recordKey(id), s.resultsKey(id), s.resultsKey(id) + ":parts", s.orgKey(orgID), s.allKey()}
	reply, err := batchRenewScript.Run(ctx, s.client.Redis(), keys, owner, lease.Milliseconds(), ttl.Milliseconds()).Int64Slice()
	if err != nil {
		return false, false, err
	}
	return reply[0] == 1, reply[1] == 1, nil
}

// Load reads one batch and its lease in one transaction, and leaves its
// results to ResultsFrom: they can be newer than the record. A
// batch that does not exist is an answer, not a failure: it never counts
// against the circuit the gateway's other Redis state shares.
func (s *BatchStore) Load(ctx context.Context, id string) (batch.StoredBatch, bool, error) {
	var stored batch.StoredBatch
	found := false
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		var record *redis.StringCmd
		var lease *redis.IntCmd
		_, err := rdb.TxPipelined(ctx, func(p redis.Pipeliner) error {
			record = p.Get(ctx, s.recordKey(id))
			lease = p.Exists(ctx, s.leaseKey(id))
			return nil
		})
		if errors.Is(record.Err(), redis.Nil) {
			return nil
		}
		if err != nil {
			return err
		}
		stored = batch.StoredBatch{
			Record:    []byte(record.Val()),
			LeaseHeld: lease.Val() > 0,
			ResultsFrom: func(ctx context.Context, from, total int) (map[int][]byte, int, error) {
				return s.resultsFrom(ctx, id, from, total)
			},
		}
		found = true
		return nil
	})
	return stored, found, err
}

func (s *BatchStore) resultsFrom(ctx context.Context, id string, from, total int) (results map[int][]byte, next int, err error) {
	err = s.client.Do(func(rdb redis.UniversalClient) error {
		results, next, err = batch.ReadResultsWithLimit(ctx, rdb, s.recordKey(id), s.resultsKey(id), from, total, s.maxCallBytes)
		return err
	})
	return results, next, err
}

// RequestCancel sets the batch's cancel request, which its owner reads at
// its next lease renewal.
func (s *BatchStore) RequestCancel(ctx context.Context, id string, ttl time.Duration) error {
	return s.client.Do(func(rdb redis.UniversalClient) error {
		return rdb.Set(ctx, s.cancelKey(id), "1", ttl).Err()
	})
}

// List reads every batch of orgID with its lease, without results.
func (s *BatchStore) List(ctx context.Context, orgID string) ([]batch.StoredBatch, error) {
	return s.listSet(ctx, s.orgKey(orgID))
}

// ListAll reads every org's batches with their leases, without results.
func (s *BatchStore) ListAll(ctx context.Context) ([]batch.StoredBatch, error) {
	return s.listSet(ctx, s.allKey())
}

// listSet reads the batches whose ids the set at key holds, each record
// with its lease, in one transaction. An id whose record has expired leaves
// the set.
func (s *BatchStore) listSet(ctx context.Context, key string) ([]batch.StoredBatch, error) {
	var out []batch.StoredBatch
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		ids, err := rdb.SMembers(ctx, key).Result()
		if err != nil || len(ids) == 0 {
			return err
		}
		records := make([]*redis.StringCmd, len(ids))
		leases := make([]*redis.IntCmd, len(ids))
		if _, err := rdb.TxPipelined(ctx, func(p redis.Pipeliner) error {
			for i, id := range ids {
				records[i] = p.Get(ctx, s.recordKey(id))
				leases[i] = p.Exists(ctx, s.leaseKey(id))
			}
			return nil
		}); err != nil && !errors.Is(err, redis.Nil) {
			return err
		}
		var expired []any
		for i, id := range ids {
			if err := records[i].Err(); errors.Is(err, redis.Nil) {
				expired = append(expired, id)
				continue
			} else if err != nil {
				return err
			}
			if err := leases[i].Err(); err != nil {
				return err
			}
			out = append(out, batch.StoredBatch{Record: []byte(records[i].Val()), LeaseHeld: leases[i].Val() > 0})
		}
		if len(expired) > 0 {
			return rdb.SRem(ctx, key, expired...).Err()
		}
		return nil
	})
	return out, err
}
