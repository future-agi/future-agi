package async

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

const (
	defaultRedisOpTimeout        = 5 * time.Second
	defaultLeaseTTL              = 30 * time.Second
	defaultPollInterval          = 100 * time.Millisecond
	defaultReapInterval          = 5 * time.Second
	minLeaseTTL                  = 50 * time.Millisecond
	maxExpiredJobIndexPruneBatch = 64
)

// redisBackend persists async jobs in Redis with fenced single-worker leases
// and pub/sub cancellation propagation across replicas:
//
//	{id}:job    hash    status, principal, org_id, fence, started_ns, payload
//	{id}:lease  string  "owner:fence" with PX TTL
//	queued      zset    queued job IDs scored by created_at (Unix ms)
//	running     set     processing job IDs monitored for expired leases
//	all         zset    tracked job IDs scored by expiry time (Unix ms)
//	cancel      pubsub  channel carrying cancelled job IDs
type redisBackend struct {
	client          *redisstate.Client
	prefix          string
	maxPayloadBytes int
	exec            func(fn func(rdb redis.UniversalClient) error) error
}

func newRedisBackend(client *redisstate.Client, prefix string) *redisBackend {
	b := &redisBackend{
		client:          client,
		prefix:          prefix,
		maxPayloadBytes: DefaultMaxPayloadBytes,
	}
	if client != nil {
		b.exec = client.Do
	}
	return b
}

func (b *redisBackend) jobKey(id string) string   { return b.prefix + "{" + id + "}:job" }
func (b *redisBackend) leaseKey(id string) string { return b.prefix + "{" + id + "}:lease" }
func (b *redisBackend) queuedKey() string         { return b.prefix + "queued" }
func (b *redisBackend) runningKey() string        { return b.prefix + "running" }
func (b *redisBackend) allKey() string            { return b.prefix + "all" }
func (b *redisBackend) cancelChannel() string     { return b.prefix + "cancel" }
func (b *redisBackend) leaseToken(l Lease) string {
	return l.Owner + ":" + strconv.FormatInt(l.Fence, 10)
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

// storedJob is the Redis persistence envelope. It preserves non-bearer
// submitter identity while keeping raw bearer credentials out of Redis.
type storedJob struct {
	ID             string                         `json:"id"`
	Status         JobStatus                      `json:"status"`
	OrgID          string                         `json:"org_id,omitempty"`
	Principal      string                         `json:"principal,omitempty"`
	EndpointType   string                         `json:"endpoint_type"`
	Request        *models.ChatCompletionRequest  `json:"request,omitempty"`
	Response       *models.ChatCompletionResponse `json:"response,omitempty"`
	Error          *models.APIError               `json:"error,omitempty"`
	Metadata       map[string]string              `json:"metadata,omitempty"`
	CreatedAt      time.Time                      `json:"created_at"`
	StartedAt      *time.Time                     `json:"started_at,omitempty"`
	CompletedAt    *time.Time                     `json:"completed_at,omitempty"`
	TTL            time.Duration                  `json:"ttl_ns,omitempty"`
	ExpiresAt      time.Time                      `json:"expires_at"`
	SubmitterKeyID string                         `json:"submitter_key_id,omitempty"`
	SubmitterOrgID string                         `json:"submitter_org_id,omitempty"`
	SubmitterHash  string                         `json:"submitter_hash,omitempty"`

	// The caller's metadata key names (never their values) and routing options.
	// A record without them decodes to a job that has none.
	CallerMetadataKeys []string               `json:"caller_metadata_keys,omitempty"`
	Routing            *models.RoutingOptions `json:"routing,omitempty"`
	// FallbackPolicy is Routing's, which leaves it out of its own JSON.
	FallbackPolicy *models.RequestFallbackPolicy `json:"fallback_policy,omitempty"`
}

func sanitizeMetadataForRedis(m map[string]string) map[string]string {
	if len(m) == 0 {
		return nil
	}
	cp := make(map[string]string, len(m))
	for k, v := range m {
		if strings.EqualFold(k, "authorization") || strings.EqualFold(k, "x-api-key") {
			continue
		}
		cp[k] = v
	}
	return cp
}

func encodeStoredJob(j *Job) ([]byte, error) {
	rec := storedJob{
		ID:             j.ID,
		Status:         j.Status,
		OrgID:          j.OrgID,
		Principal:      j.Principal,
		EndpointType:   j.EndpointType,
		Request:        j.Request,
		Response:       j.Response,
		Error:          j.Error,
		Metadata:       sanitizeMetadataForRedis(j.Metadata),
		CreatedAt:      j.CreatedAt,
		StartedAt:      j.StartedAt,
		CompletedAt:    j.CompletedAt,
		TTL:            j.TTL,
		ExpiresAt:      j.ExpiresAt,
		SubmitterKeyID: j.SubmitterKeyID,
		SubmitterOrgID: j.SubmitterOrgID,
		SubmitterHash:  j.SubmitterHash,

		CallerMetadataKeys: j.CallerMetadataKeys,
		Routing:            j.Routing,
	}
	if j.Routing != nil {
		rec.FallbackPolicy = j.Routing.FallbackPolicy
	}
	return json.Marshal(rec)
}

// endedJob is j, which has ended, without what its run needed: the request, its options and
// the metadata. Whose job it is, its times and its result stay, which is all that
// ToResponse reads.
func endedJob(j *Job) *Job {
	ended := *j
	ended.Request, ended.Metadata, ended.CallerMetadataKeys, ended.Routing = nil, nil, nil, nil
	return &ended
}

// storedRouting returns r, decoded from a record, with its unset raw JSON fields
// nil. Such a field is encoded as null and decodes to the bytes "null", which
// readers would take for a value the caller sent.
func storedRouting(r *models.RoutingOptions) *models.RoutingOptions {
	if r == nil {
		return nil
	}
	for _, raw := range []*json.RawMessage{&r.Plugins, &r.Transforms, &r.Caching} {
		if string(*raw) == "null" {
			*raw = nil
		}
	}
	return r
}

func decodeStoredJob(raw string) (*Job, error) {
	if raw == "" {
		return nil, errors.New("empty job payload")
	}
	var rec storedJob
	if err := json.Unmarshal([]byte(raw), &rec); err != nil {
		return nil, err
	}
	if rec.Routing != nil {
		rec.Routing.FallbackPolicy = rec.FallbackPolicy
	}
	return &Job{
		ID:             rec.ID,
		Status:         rec.Status,
		OrgID:          rec.OrgID,
		Principal:      rec.Principal,
		EndpointType:   rec.EndpointType,
		Request:        rec.Request,
		Response:       rec.Response,
		Error:          rec.Error,
		Metadata:       rec.Metadata,
		CreatedAt:      rec.CreatedAt,
		StartedAt:      rec.StartedAt,
		CompletedAt:    rec.CompletedAt,
		TTL:            rec.TTL,
		ExpiresAt:      rec.ExpiresAt,
		SubmitterKeyID: rec.SubmitterKeyID,
		SubmitterOrgID: rec.SubmitterOrgID,
		SubmitterHash:  rec.SubmitterHash,

		CallerMetadataKeys: rec.CallerMetadataKeys,
		Routing:            storedRouting(rec.Routing),
	}, nil
}

func jobTTLMs(j *Job, now time.Time) int64 {
	var rem time.Duration
	if !j.ExpiresAt.IsZero() {
		rem = j.ExpiresAt.Sub(now)
		if rem <= 0 {
			return 0
		}
	} else if j.TTL > 0 {
		rem = j.TTL + 24*time.Hour
	} else {
		rem = DefaultResultTTL + 24*time.Hour
	}
	ms := rem.Milliseconds()
	if ms <= 0 {
		ms = 1
	}
	return ms
}

var (
	asyncPutScript = redis.NewScript(`
redis.call('HSET', KEYS[1], 'status', ARGV[1], 'principal', ARGV[2], 'org_id', ARGV[3], 'fence', 0, 'payload', ARGV[4])
local ttl = tonumber(ARGV[5])
if ttl > 0 then
  redis.call('PEXPIRE', KEYS[1], ttl)
end
return 1
`)
	asyncClaimScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return {0, ''} end
local st = redis.call('HGET', KEYS[1], 'status')
if st == 'processing' then return {-2, ''} end
if st ~= 'queued' then return {0, ''} end
if redis.call('EXISTS', KEYS[2]) == 1 then return {-1, ''} end
local fence = redis.call('HINCRBY', KEYS[1], 'fence', 1)
redis.call('HSET', KEYS[1], 'status', 'processing', 'started_ns', ARGV[3])
redis.call('SET', KEYS[2], ARGV[1] .. ':' .. fence, 'PX', tonumber(ARGV[2]))
return {fence, redis.call('HGET', KEYS[1], 'payload') or ''}
`)
	asyncRenewScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
if redis.call('HGET', KEYS[1], 'status') ~= 'processing' then return 0 end
if redis.call('GET', KEYS[2]) ~= ARGV[1] then return 0 end
redis.call('PEXPIRE', KEYS[2], tonumber(ARGV[2]))
return 1
`)
	asyncFinishScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then
  if redis.call('GET', KEYS[2]) == ARGV[1] then redis.call('DEL', KEYS[2]) end
  return 0
end
if redis.call('GET', KEYS[2]) ~= ARGV[1] then return 0 end
redis.call('HSET', KEYS[1], 'status', ARGV[2], 'payload', ARGV[3])
local ttl = tonumber(ARGV[4])
if ttl > 0 then
  redis.call('PEXPIRE', KEYS[1], ttl)
end
redis.call('DEL', KEYS[2])
return 1
`)
	// The status and payload are read in the step that removes the job, so
	// they say whether a worker had claimed it. The queued index is on another
	// hash slot than {id}; a claim refuses an entry left there without its job.
	asyncCancelScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return {0, '', ''} end
if ARGV[1] == '1' and (redis.call('HGET', KEYS[1], 'principal') or '') ~= ARGV[2] then
  return {0, '', ''}
end
local st = redis.call('HGET', KEYS[1], 'status') or ''
local payload = redis.call('HGET', KEYS[1], 'payload') or ''
redis.call('DEL', KEYS[1], KEYS[2])
return {1, st, payload}
`)
	asyncUpdateScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
redis.call('HSET', KEYS[1], 'status', ARGV[1], 'payload', ARGV[2])
local ttl = tonumber(ARGV[3])
if ttl > 0 then
  redis.call('PEXPIRE', KEYS[1], ttl)
end
return 1
`)
	asyncCheckExpiredScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return {-1, ''} end
if redis.call('HGET', KEYS[1], 'status') ~= 'processing' then return {-1, ''} end
if redis.call('EXISTS', KEYS[2]) == 1 then return {0, ''} end
return {tonumber(redis.call('HGET', KEYS[1], 'fence') or '0'), redis.call('HGET', KEYS[1], 'payload') or ''}
`)
	asyncMarkInterruptedScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
if redis.call('HGET', KEYS[1], 'status') ~= 'processing' then return 0 end
if redis.call('EXISTS', KEYS[2]) == 1 then return 0 end
if tonumber(redis.call('HGET', KEYS[1], 'fence') or '0') ~= tonumber(ARGV[1]) then return 0 end
redis.call('HSET', KEYS[1], 'status', 'failed', 'payload', ARGV[2])
local ttl = tonumber(ARGV[3])
if ttl > 0 then
  redis.call('PEXPIRE', KEYS[1], ttl)
end
return 1
`)
	asyncPruneExpiredIndexScript = redis.NewScript(`
local expired = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, tonumber(ARGV[2]))
if #expired > 0 then
  redis.call('ZREM', KEYS[1], unpack(expired))
end
return #expired
`)
)

func jobExpiresAtMs(j *Job, now time.Time) int64 {
	if !j.ExpiresAt.IsZero() {
		return j.ExpiresAt.UnixMilli()
	}
	return now.UnixMilli() + jobTTLMs(j, now)
}

func (b *redisBackend) pruneAllIndex(ctx context.Context, nowMs int64) {
	_ = b.do("prune_all", func(rdb redis.UniversalClient) error {
		return asyncPruneExpiredIndexScript.Run(ctx, rdb,
			[]string{b.allKey()},
			strconv.FormatInt(nowMs, 10),
			maxExpiredJobIndexPruneBatch,
		).Err()
	})
}

func (b *redisBackend) payloadLimit() int {
	if b.maxPayloadBytes > 0 {
		return b.maxPayloadBytes
	}
	return DefaultMaxPayloadBytes
}

func (b *redisBackend) put(job *Job) error {
	payload, err := encodeStoredJob(job)
	if err != nil {
		return &StoreError{Op: "put"}
	}
	if len(payload) > b.payloadLimit() {
		return ErrPayloadTooLarge
	}
	now := time.Now()
	ttlMs := jobTTLMs(job, now)
	if !job.ExpiresAt.IsZero() && ttlMs == 0 {
		return ErrJobExpired
	}

	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	if err := b.do("put", func(rdb redis.UniversalClient) error {
		return asyncPutScript.Run(ctx, rdb,
			[]string{b.jobKey(job.ID)},
			string(job.Status),
			job.Principal,
			job.OrgID,
			string(payload),
			ttlMs,
		).Err()
	}); err != nil {
		return err
	}

	expScore := float64(jobExpiresAtMs(job, now))
	if err := b.do("put_index", func(rdb redis.UniversalClient) error {
		pipe := rdb.Pipeline()
		pipe.ZAdd(ctx, b.allKey(), redis.Z{Score: expScore, Member: job.ID})
		if job.Status == StatusQueued {
			score := float64(job.CreatedAt.UnixMilli())
			if job.CreatedAt.IsZero() {
				score = float64(now.UnixMilli())
			}
			pipe.ZAdd(ctx, b.queuedKey(), redis.Z{Score: score, Member: job.ID})
		}
		_, pipeErr := pipe.Exec(ctx)
		return pipeErr
	}); err != nil {
		_ = b.do("put_rollback", func(rdb redis.UniversalClient) error {
			return rdb.Del(ctx, b.jobKey(job.ID)).Err()
		})
		return err
	}
	b.pruneAllIndex(ctx, now.UnixMilli())
	return nil
}

func (b *redisBackend) get(id string) (*Job, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var result *Job
	err := b.do("get", func(rdb redis.UniversalClient) error {
		fields, err := rdb.HGetAll(ctx, b.jobKey(id)).Result()
		if err != nil {
			return err
		}
		if len(fields) == 0 {
			return nil
		}
		job, err := decodeStoredJob(fields["payload"])
		if err != nil {
			return err
		}
		if st := fields["status"]; st != "" {
			job.Status = JobStatus(st)
		}
		if startedStr := fields["started_ns"]; startedStr != "" && job.StartedAt == nil {
			if ns, parseErr := strconv.ParseInt(startedStr, 10, 64); parseErr == nil && ns > 0 {
				t := time.Unix(0, ns)
				job.StartedAt = &t
			}
		}
		if !job.ExpiresAt.IsZero() && time.Now().After(job.ExpiresAt) {
			return nil
		}
		result = job
		return nil
	})
	if err != nil {
		return nil, err
	}
	return result, nil
}

func (b *redisBackend) update(id string, fn func(job *Job)) (bool, error) {
	job, err := b.get(id)
	if err != nil || job == nil {
		return false, err
	}
	fn(job)
	payload, err := encodeStoredJob(job)
	if err != nil {
		return false, &StoreError{Op: "update"}
	}
	if len(payload) > b.payloadLimit() {
		return false, ErrPayloadTooLarge
	}
	ttlMs := jobTTLMs(job, time.Now())

	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var updated bool
	err = b.do("update", func(rdb redis.UniversalClient) error {
		n, err := asyncUpdateScript.Run(ctx, rdb,
			[]string{b.jobKey(id)},
			string(job.Status),
			string(payload),
			ttlMs,
		).Int64()
		if err != nil {
			return err
		}
		updated = n == 1
		return nil
	})
	if err != nil {
		return false, err
	}
	if updated {
		now := time.Now()
		expScore := float64(jobExpiresAtMs(job, now))
		_ = b.do("update_index", func(rdb redis.UniversalClient) error {
			pipe := rdb.Pipeline()
			pipe.ZAdd(ctx, b.allKey(), redis.Z{Score: expScore, Member: id})
			if job.Status != StatusQueued {
				pipe.ZRem(ctx, b.queuedKey(), id)
			}
			_, pipeErr := pipe.Exec(ctx)
			return pipeErr
		})
		b.pruneAllIndex(ctx, now.UnixMilli())
	}
	return updated, nil
}

// cancel removes the job, if principal (nil accepts any) owns it, and returns
// it with the status it had when it was removed, or nil when none was removed.
// A removed job whose payload cannot be read has only its ID and status.
func (b *redisBackend) cancel(id string, principal *string) (*Job, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	checkPrincipal := "0"
	principalVal := ""
	if principal != nil {
		checkPrincipal = "1"
		principalVal = *principal
	}

	var deleted int64
	var status, rawPayload string
	if err := b.do("cancel", func(rdb redis.UniversalClient) error {
		res, err := asyncCancelScript.Run(ctx, rdb,
			[]string{b.jobKey(id), b.leaseKey(id)},
			checkPrincipal,
			principalVal,
		).Slice()
		if err != nil {
			return err
		}
		if len(res) >= 3 {
			deleted, _ = res[0].(int64)
			status, _ = res[1].(string)
			rawPayload, _ = res[2].(string)
		}
		return nil
	}); err != nil {
		return nil, err
	}
	if deleted != 1 {
		return nil, nil
	}

	_ = b.do("cancel_notify", func(rdb redis.UniversalClient) error {
		pipe := rdb.Pipeline()
		pipe.ZRem(ctx, b.queuedKey(), id)
		pipe.SRem(ctx, b.runningKey(), id)
		pipe.ZRem(ctx, b.allKey(), id)
		pipe.Publish(ctx, b.cancelChannel(), id)
		_, err := pipe.Exec(ctx)
		return err
	})
	b.pruneAllIndex(ctx, time.Now().UnixMilli())

	job, err := decodeStoredJob(rawPayload)
	if err != nil {
		job = &Job{ID: id}
	}
	job.Status = JobStatus(status)
	return job, nil
}

func (b *redisBackend) listQueued(limit int64) ([]string, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var ids []string
	err := b.do("list_queued", func(rdb redis.UniversalClient) error {
		got, err := rdb.ZRange(ctx, b.queuedKey(), 0, limit-1).Result()
		if err != nil {
			return err
		}
		ids = got
		return nil
	})
	if err != nil {
		return nil, err
	}
	return ids, nil
}

func (b *redisBackend) claimLease(id, owner string, leaseTTL time.Duration) (Lease, *Job, error) {
	if leaseTTL < minLeaseTTL {
		leaseTTL = minLeaseTTL
	}
	now := time.Now()
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	// Register the job in runningKey BEFORE claiming so a crash immediately
	// after asyncClaimScript still leaves the job visible to reapExpiredLeases.
	// If the claim does not proceed, reapExpiredLeases safely prunes non-processing
	// entries from runningKey without affecting queued jobs.
	if err := b.do("claim_track", func(rdb redis.UniversalClient) error {
		return rdb.SAdd(ctx, b.runningKey(), id).Err()
	}); err != nil {
		return Lease{}, nil, err
	}

	var fence int64
	var rawPayload string
	if err := b.do("claim", func(rdb redis.UniversalClient) error {
		res, err := asyncClaimScript.Run(ctx, rdb,
			[]string{b.jobKey(id), b.leaseKey(id)},
			owner,
			leaseTTL.Milliseconds(),
			strconv.FormatInt(now.UnixNano(), 10),
		).Slice()
		if err != nil {
			return err
		}
		if len(res) >= 1 {
			fence, _ = res[0].(int64)
		}
		if len(res) >= 2 {
			rawPayload, _ = res[1].(string)
		}
		return nil
	}); err != nil {
		return Lease{}, nil, err
	}

	if fence == -2 {
		// Already processing (e.g. a previous worker crashed between claim and
		// index update). Keep it tracked in runningKey for lease-expiry reaping
		// before pruning the stale queued index entry.
		_ = b.do("claim_repair", func(rdb redis.UniversalClient) error {
			pipe := rdb.Pipeline()
			pipe.SAdd(ctx, b.runningKey(), id)
			pipe.ZRem(ctx, b.queuedKey(), id)
			_, pipeErr := pipe.Exec(ctx)
			return pipeErr
		})
		return Lease{}, nil, nil
	}
	if fence == 0 {
		// Missing or terminal — prune stale queue and running entries.
		_ = b.do("claim_prune", func(rdb redis.UniversalClient) error {
			pipe := rdb.Pipeline()
			pipe.ZRem(ctx, b.queuedKey(), id)
			pipe.SRem(ctx, b.runningKey(), id)
			_, pipeErr := pipe.Exec(ctx)
			return pipeErr
		})
		return Lease{}, nil, nil
	}
	if fence < 0 {
		// Already leased by another worker.
		return Lease{}, nil, nil
	}

	job, err := decodeStoredJob(rawPayload)
	if err != nil {
		return Lease{}, nil, &StoreError{Op: "claim_decode"}
	}
	job.Status = StatusProcessing
	job.StartedAt = &now

	_ = b.do("claim_index", func(rdb redis.UniversalClient) error {
		pipe := rdb.Pipeline()
		pipe.ZRem(ctx, b.queuedKey(), id)
		pipe.SAdd(ctx, b.runningKey(), id)
		_, pipeErr := pipe.Exec(ctx)
		return pipeErr
	})

	return Lease{JobID: id, Owner: owner, Fence: fence}, job, nil
}

func (b *redisBackend) renewLease(lease Lease, leaseTTL time.Duration) (bool, error) {
	if leaseTTL < minLeaseTTL {
		leaseTTL = minLeaseTTL
	}
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var ok bool
	err := b.do("renew", func(rdb redis.UniversalClient) error {
		n, err := asyncRenewScript.Run(ctx, rdb,
			[]string{b.jobKey(lease.JobID), b.leaseKey(lease.JobID)},
			b.leaseToken(lease),
			leaseTTL.Milliseconds(),
		).Int64()
		if err != nil {
			return err
		}
		ok = n == 1
		return nil
	})
	if err != nil {
		return false, err
	}
	return ok, nil
}

func (b *redisBackend) finishLease(lease Lease, job *Job) error {
	payload, err := encodeStoredJob(job)
	if err != nil {
		return &StoreError{Op: "finish"}
	}
	if len(payload) > b.payloadLimit() {
		return ErrPayloadTooLarge
	}
	ttlMs := jobTTLMs(job, time.Now())

	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var committed bool
	if err := b.do("finish", func(rdb redis.UniversalClient) error {
		n, err := asyncFinishScript.Run(ctx, rdb,
			[]string{b.jobKey(lease.JobID), b.leaseKey(lease.JobID)},
			b.leaseToken(lease),
			string(job.Status),
			string(payload),
			ttlMs,
		).Int64()
		if err != nil {
			return err
		}
		committed = n == 1
		return nil
	}); err != nil {
		return err
	}

	if !committed {
		// Keep the job in runningKey so reapExpiredLeases can transition the
		// still-processing job to failed once the expired lease is observed.
		return ErrLeaseLost
	}
	now := time.Now()
	expScore := float64(jobExpiresAtMs(job, now))
	_ = b.do("finish_index", func(rdb redis.UniversalClient) error {
		pipe := rdb.Pipeline()
		pipe.SRem(ctx, b.runningKey(), lease.JobID)
		pipe.ZAdd(ctx, b.allKey(), redis.Z{Score: expScore, Member: lease.JobID})
		_, pipeErr := pipe.Exec(ctx)
		return pipeErr
	})
	b.pruneAllIndex(ctx, now.UnixMilli())
	return nil
}

func (b *redisBackend) reapExpiredLeases(now time.Time) (int, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var running []string
	if err := b.do("reap_list", func(rdb redis.UniversalClient) error {
		got, err := rdb.SMembers(ctx, b.runningKey()).Result()
		if err != nil {
			return err
		}
		running = got
		return nil
	}); err != nil {
		return 0, err
	}

	reaped := 0
	for _, id := range running {
		var fence int64
		var rawPayload string
		if err := b.do("reap_check", func(rdb redis.UniversalClient) error {
			res, err := asyncCheckExpiredScript.Run(ctx, rdb,
				[]string{b.jobKey(id), b.leaseKey(id)},
			).Slice()
			if err != nil {
				return err
			}
			if len(res) >= 1 {
				fence, _ = res[0].(int64)
			}
			if len(res) >= 2 {
				rawPayload, _ = res[1].(string)
			}
			return nil
		}); err != nil {
			return reaped, err
		}

		if fence < 0 {
			_ = b.do("reap_prune", func(rdb redis.UniversalClient) error {
				return rdb.SRem(ctx, b.runningKey(), id).Err()
			})
			continue
		}
		if fence == 0 {
			continue // lease still alive
		}

		job, err := decodeStoredJob(rawPayload)
		if err != nil {
			_ = b.do("reap_prune", func(rdb redis.UniversalClient) error {
				return rdb.SRem(ctx, b.runningKey(), id).Err()
			})
			continue
		}
		completedAt := now
		job.Status = StatusFailed
		job.CompletedAt = &completedAt
		job.Error = &models.APIError{
			Status:  http.StatusServiceUnavailable,
			Type:    models.ErrTypeServer,
			Code:    "job_interrupted",
			Message: "Async job was interrupted before completion",
		}
		ttl := job.TTL
		if ttl <= 0 {
			ttl = DefaultResultTTL
		}
		job.ExpiresAt = completedAt.Add(ttl)

		payload, err := encodeStoredJob(endedJob(job))
		if err != nil || len(payload) > b.payloadLimit() {
			continue
		}
		var marked bool
		if err := b.do("reap_mark", func(rdb redis.UniversalClient) error {
			n, err := asyncMarkInterruptedScript.Run(ctx, rdb,
				[]string{b.jobKey(id), b.leaseKey(id)},
				fence,
				string(payload),
				jobTTLMs(job, now),
			).Int64()
			if err != nil {
				return err
			}
			marked = n == 1
			return nil
		}); err != nil {
			return reaped, err
		}
		if marked {
			reaped++
			expScore := float64(jobExpiresAtMs(job, now))
			_ = b.do("reap_done", func(rdb redis.UniversalClient) error {
				pipe := rdb.Pipeline()
				pipe.SRem(ctx, b.runningKey(), id)
				pipe.ZAdd(ctx, b.allKey(), redis.Z{Score: expScore, Member: id})
				_, pipeErr := pipe.Exec(ctx)
				return pipeErr
			})
		}
	}
	b.pruneAllIndex(ctx, now.UnixMilli())
	return reaped, nil
}

func (b *redisBackend) count() (int, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	b.pruneAllIndex(ctx, time.Now().UnixMilli())

	var ids []string
	if err := b.do("count_ids", func(rdb redis.UniversalClient) error {
		got, err := rdb.ZRange(ctx, b.allKey(), 0, -1).Result()
		if err != nil {
			return err
		}
		ids = got
		return nil
	}); err != nil {
		return 0, err
	}
	if len(ids) == 0 {
		return 0, nil
	}

	var live int
	var stale []any
	if err := b.do("count_exists", func(rdb redis.UniversalClient) error {
		pipe := rdb.Pipeline()
		cmds := make([]*redis.IntCmd, len(ids))
		for i, id := range ids {
			cmds[i] = pipe.Exists(ctx, b.jobKey(id))
		}
		if _, err := pipe.Exec(ctx); err != nil {
			return err
		}
		for i, cmd := range cmds {
			n, err := cmd.Result()
			if err != nil {
				return err
			}
			if n > 0 {
				live++
			} else {
				stale = append(stale, ids[i])
			}
		}
		return nil
	}); err != nil {
		return 0, err
	}

	if len(stale) > 0 {
		_ = b.do("count_prune", func(rdb redis.UniversalClient) error {
			return rdb.ZRem(ctx, b.allKey(), stale...).Err()
		})
	}
	return live, nil
}

func (b *redisBackend) subscribeCancels(ctx context.Context, onCancel func(jobID string)) {
	if b.client == nil {
		<-ctx.Done()
		return
	}
	for {
		if ctx.Err() != nil {
			return
		}
		b.subscribeCancelsOnce(ctx, onCancel)
		select {
		case <-ctx.Done():
			return
		case <-time.After(500 * time.Millisecond):
		}
	}
}

func (b *redisBackend) subscribeCancelsOnce(ctx context.Context, onCancel func(jobID string)) {
	sub := b.client.Redis().Subscribe(ctx, b.cancelChannel())
	defer sub.Close()
	ch := sub.Channel()
	for {
		select {
		case <-ctx.Done():
			return
		case msg, ok := <-ch:
			if !ok {
				return
			}
			if msg.Payload != "" {
				onCancel(msg.Payload)
			}
		}
	}
}
