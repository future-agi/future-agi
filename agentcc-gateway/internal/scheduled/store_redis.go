package scheduled

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strconv"
	"sync/atomic"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

const (
	defaultRedisOpTimeout = 5 * time.Second
	minActiveJobMargin    = 24 * time.Hour
	minLeaseTTL           = 50 * time.Millisecond
)

// RedisStore keeps scheduled jobs in Redis so every gateway replica can read,
// list, cancel, and claim them. Per-job keys share the {id} hash tag so every
// atomic state transition runs on a single Redis Cluster slot:
//
//	{id}:job              hash   status, principal, org_id, timestamps, fence, error, payload
//	{id}:lease            string "owner:fence" with PX TTL
//	due                   zset   pending job IDs scored by scheduled_at (Unix ms)
//	running               set    running job IDs monitored for expired leases
//	principal:{principal} zset   job IDs owned by principal scored by created_at (Unix ms)
//	org:{orgID}           zset   job IDs for orgID scored by created_at (Unix ms)
//	org:{orgID}:pending   set    pending job IDs counted against maxPendingJobs
//
// All backend errors surface exclusively as *StoreError without leaking keys,
// job IDs, request bodies, or raw Redis error text.
type RedisStore struct {
	client           *redisstate.Client
	prefix           string
	maxPendingJobs   int
	maxScheduleAhead time.Duration
	resultTTL        atomic.Int64 // nanoseconds
	// exec runs a Redis operation through the client's circuit breaker.
	// Kept as a field so tests can inject backend failures.
	exec func(fn func(rdb redis.UniversalClient) error) error
}

// NewRedisStore creates a Redis-backed scheduled job store under prefix.
func NewRedisStore(client *redisstate.Client, prefix string, maxPendingJobs int, maxScheduleAhead time.Duration) *RedisStore {
	if maxPendingJobs <= 0 {
		maxPendingJobs = 1000
	}
	if maxScheduleAhead <= 0 {
		maxScheduleAhead = 168 * time.Hour
	}
	s := &RedisStore{
		client:           client,
		prefix:           prefix,
		maxPendingJobs:   maxPendingJobs,
		maxScheduleAhead: maxScheduleAhead,
		exec:             client.Do,
	}
	s.resultTTL.Store(int64(defaultStoreResultTTL))
	return s
}

// SetResultTTL sets how long completed, failed, and cancelled jobs stay
// readable before expiring.
func (s *RedisStore) SetResultTTL(ttl time.Duration) {
	if ttl <= 0 {
		ttl = defaultStoreResultTTL
	}
	s.resultTTL.Store(int64(ttl))
}

func (s *RedisStore) getResultTTL() time.Duration {
	if ttl := time.Duration(s.resultTTL.Load()); ttl > 0 {
		return ttl
	}
	return defaultStoreResultTTL
}

func (s *RedisStore) jobKey(id string) string        { return s.prefix + "{" + id + "}:job" }
func (s *RedisStore) leaseKey(id string) string      { return s.prefix + "{" + id + "}:lease" }
func (s *RedisStore) dueKey() string                 { return s.prefix + "due" }
func (s *RedisStore) runningKey() string             { return s.prefix + "running" }
func (s *RedisStore) principalKey(p string) string   { return s.prefix + "principal:" + p }
func (s *RedisStore) orgKey(orgID string) string     { return s.prefix + "org:" + orgID }
func (s *RedisStore) orgPendingKey(id string) string { return s.prefix + "org:" + id + ":pending" }
func (s *RedisStore) leaseToken(l Lease) string {
	return l.Owner + ":" + strconv.FormatInt(l.Fence, 10)
}

func (s *RedisStore) do(op string, fn func(rdb redis.UniversalClient) error) error {
	if s.exec == nil {
		return &StoreError{Op: op}
	}
	if err := s.exec(fn); err != nil {
		return &StoreError{Op: op, CircuitOpen: errors.Is(err, redisstate.ErrCircuitOpen)}
	}
	return nil
}

// storedJob is the internal Redis persistence envelope. It preserves execution
// authorization metadata (Principal, Submitter, ClientIP, Headers) that is
// deliberately tagged json:"-" on ScheduledJob so HTTP handlers never emit it.
type storedJob struct {
	ID             string            `json:"id"`
	OrgID          string            `json:"org_id,omitempty"`
	Principal      string            `json:"principal,omitempty"`
	Status         string            `json:"status"`
	ScheduledAt    time.Time         `json:"scheduled_at"`
	CreatedAt      time.Time         `json:"created_at"`
	UpdatedAt      time.Time         `json:"updated_at"`
	Request        json.RawMessage   `json:"request"`
	Model          string            `json:"model"`
	Response       json.RawMessage   `json:"response,omitempty"`
	Error          string            `json:"error,omitempty"`
	Attempts       int               `json:"attempts"`
	MaxAttempts    int               `json:"max_attempts"`
	WebhookURL     string            `json:"webhook_url,omitempty"`
	Metadata       map[string]string `json:"metadata,omitempty"`
	ExpiresAt      time.Time         `json:"expires_at,omitempty"`
	SubmitterKeyID string            `json:"submitter_key_id,omitempty"`
	SubmitterOrgID string            `json:"submitter_org_id,omitempty"`
	SubmitterHash  string            `json:"submitter_hash,omitempty"`
	ClientIP       string            `json:"client_ip,omitempty"`
	Headers        map[string]string `json:"headers,omitempty"`
}

func encodeStoredJob(j *ScheduledJob) ([]byte, error) {
	c := cloneJob(j)
	rec := storedJob{
		ID:             c.ID,
		OrgID:          c.OrgID,
		Principal:      c.Principal,
		Status:         c.Status,
		ScheduledAt:    c.ScheduledAt,
		CreatedAt:      c.CreatedAt,
		UpdatedAt:      c.UpdatedAt,
		Request:        c.Request,
		Model:          c.Model,
		Response:       c.Response,
		Error:          c.Error,
		Attempts:       c.Attempts,
		MaxAttempts:    c.MaxAttempts,
		WebhookURL:     c.WebhookURL,
		Metadata:       c.Metadata,
		ExpiresAt:      c.ExpiresAt,
		SubmitterKeyID: c.Submitter.KeyID,
		SubmitterOrgID: c.Submitter.OrgID,
		SubmitterHash:  c.SubmitterHash,
		ClientIP:       c.ClientIP,
		Headers:        c.Headers,
	}
	return json.Marshal(rec)
}

func decodeStoredJob(fields map[string]string) (*ScheduledJob, error) {
	raw := fields["payload"]
	if raw == "" {
		return nil, ErrJobNotFound
	}
	var rec storedJob
	if err := json.Unmarshal([]byte(raw), &rec); err != nil {
		return nil, err
	}
	job := &ScheduledJob{
		ID:            rec.ID,
		OrgID:         rec.OrgID,
		Principal:     rec.Principal,
		Status:        rec.Status,
		ScheduledAt:   rec.ScheduledAt,
		CreatedAt:     rec.CreatedAt,
		UpdatedAt:     rec.UpdatedAt,
		Request:       rec.Request,
		Model:         rec.Model,
		Response:      rec.Response,
		Error:         rec.Error,
		Attempts:      rec.Attempts,
		MaxAttempts:   rec.MaxAttempts,
		WebhookURL:    rec.WebhookURL,
		Metadata:      rec.Metadata,
		ExpiresAt:     rec.ExpiresAt,
		SubmitterHash: rec.SubmitterHash,
		ClientIP:      rec.ClientIP,
		Headers:       rec.Headers,
	}
	if rec.SubmitterKeyID != "" || rec.SubmitterOrgID != "" || rec.SubmitterHash != "" {
		k := &auth.APIKey{
			ID:       rec.SubmitterKeyID,
			KeyHash:  rec.SubmitterHash,
			Metadata: map[string]string{"org_id": rec.SubmitterOrgID},
		}
		job.Submitter = k.ScheduledIdentity()
	}
	// Overlay authoritative hash fields updated by Lua scripts.
	if status := fields["status"]; status != "" {
		job.Status = status
	}
	if principal, ok := fields["principal"]; ok {
		job.Principal = principal
	}
	if orgID, ok := fields["org_id"]; ok {
		job.OrgID = orgID
	}
	if t, ok := parseNanos(fields["scheduled_at_ns"]); ok {
		job.ScheduledAt = t
	}
	if t, ok := parseNanos(fields["created_at_ns"]); ok {
		job.CreatedAt = t
	}
	if t, ok := parseNanos(fields["updated_at_ns"]); ok {
		job.UpdatedAt = t
	}
	if rawExp, ok := fields["expires_at_ns"]; ok {
		if t, ok := parseNanos(rawExp); ok {
			job.ExpiresAt = t
		} else {
			job.ExpiresAt = time.Time{}
		}
	}
	if errMsg, ok := fields["error"]; ok {
		job.Error = errMsg
	}
	return job, nil
}

// formatNanos encodes t as a fixed-width 20-digit unsigned nanosecond string so
// Lua 5.1 compares timestamps with exact nanosecond precision without float64
// rounding. Zero or pre-epoch times encode as all zeros.
func formatNanos(t time.Time) string {
	if t.IsZero() {
		return "00000000000000000000"
	}
	ns := t.UnixNano()
	if ns <= 0 {
		return "00000000000000000000"
	}
	return fmt.Sprintf("%020d", ns)
}

func parseNanos(raw string) (time.Time, bool) {
	if raw == "" {
		return time.Time{}, false
	}
	ns, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || ns <= 0 {
		return time.Time{}, false
	}
	return time.Unix(0, ns).UTC(), true
}

func (s *RedisStore) ttlForJob(job *ScheduledJob, now time.Time) time.Duration {
	resultTTL := s.getResultTTL()
	if job.IsTerminal() {
		if !job.ExpiresAt.IsZero() {
			if rem := job.ExpiresAt.Sub(now); rem > 0 {
				return rem
			}
			return time.Millisecond
		}
		return resultTTL
	}
	untilDue := job.ScheduledAt.Sub(now)
	if untilDue < 0 {
		untilDue = 0
	}
	margin := resultTTL
	if margin < minActiveJobMargin {
		margin = minActiveJobMargin
	}
	return untilDue + margin + time.Hour
}

func (s *RedisStore) activeRunningTTL() time.Duration {
	margin := s.getResultTTL()
	if margin < minActiveJobMargin {
		margin = minActiveJobMargin
	}
	return margin + time.Hour
}

func msAtLeastOne(d time.Duration) int64 {
	if ms := d.Milliseconds(); ms > 0 {
		return ms
	}
	return 1
}

var (
	createJobScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
redis.call('HSET', KEYS[1],
  'status', ARGV[1],
  'principal', ARGV[2],
  'org_id', ARGV[3],
  'scheduled_at_ns', ARGV[4],
  'created_at_ns', ARGV[5],
  'updated_at_ns', ARGV[6],
  'expires_at_ns', ARGV[7],
  'error', ARGV[8],
  'fence', 0,
  'payload', ARGV[9])
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[10]))
return 1
`)

	updateJobScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
redis.call('HSET', KEYS[1],
  'status', ARGV[1],
  'principal', ARGV[2],
  'org_id', ARGV[3],
  'scheduled_at_ns', ARGV[4],
  'created_at_ns', ARGV[5],
  'updated_at_ns', ARGV[6],
  'expires_at_ns', ARGV[7],
  'error', ARGV[8],
  'payload', ARGV[9])
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[10]))
return 1
`)

	cancelForPrincipalScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return -1 end
local owner = redis.call('HGET', KEYS[1], 'principal')
if ARGV[1] == '' or owner ~= ARGV[1] then return -1 end
if redis.call('HGET', KEYS[1], 'status') ~= 'pending' then return 0 end
redis.call('HSET', KEYS[1],
  'status', 'cancelled',
  'updated_at_ns', ARGV[2],
  'expires_at_ns', ARGV[3])
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[4]))
return 1
`)

	claimLeaseScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return {} end
if redis.call('HGET', KEYS[1], 'status') ~= 'pending' then return {} end
local sched = redis.call('HGET', KEYS[1], 'scheduled_at_ns')
if not sched or sched > ARGV[2] then return {} end
if redis.call('EXISTS', KEYS[2]) == 1 then return {} end
local fence = redis.call('HINCRBY', KEYS[1], 'fence', 1)
redis.call('HSET', KEYS[1], 'status', 'running', 'updated_at_ns', ARGV[2])
redis.call('SET', KEYS[2], ARGV[1] .. ':' .. fence, 'PX', tonumber(ARGV[3]))
local curTTL = redis.call('PTTL', KEYS[1])
local minTTL = tonumber(ARGV[4])
if curTTL > 0 and curTTL < minTTL then
  redis.call('PEXPIRE', KEYS[1], minTTL)
end
return {
  tostring(fence),
  redis.call('HGET', KEYS[1], 'principal') or '',
  redis.call('HGET', KEYS[1], 'org_id') or '',
  sched,
  redis.call('HGET', KEYS[1], 'created_at_ns') or '00000000000000000000',
  ARGV[2],
  redis.call('HGET', KEYS[1], 'expires_at_ns') or '00000000000000000000',
  redis.call('HGET', KEYS[1], 'error') or '',
  redis.call('HGET', KEYS[1], 'payload') or ''
}
`)

	renewLeaseScript = redis.NewScript(`
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
if redis.call('EXISTS', KEYS[2]) == 0 then return 0 end
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]))
local curTTL = redis.call('PTTL', KEYS[2])
local minTTL = tonumber(ARGV[3])
if curTTL > 0 and curTTL < minTTL then
  redis.call('PEXPIRE', KEYS[2], minTTL)
end
return 1
`)

	finishLeaseScript = redis.NewScript(`
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return -1 end
if redis.call('EXISTS', KEYS[2]) == 0 then return -2 end
redis.call('HSET', KEYS[2],
  'status', ARGV[2],
  'scheduled_at_ns', ARGV[3],
  'updated_at_ns', ARGV[4],
  'expires_at_ns', ARGV[5],
  'error', ARGV[6],
  'payload', ARGV[7])
redis.call('PEXPIRE', KEYS[2], tonumber(ARGV[8]))
redis.call('DEL', KEYS[1])
return 1
`)

	reapExpiredLeaseScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return -1 end
local status = redis.call('HGET', KEYS[1], 'status')
if status == 'pending' then return -2 end
if status ~= 'running' then return 0 end
if redis.call('EXISTS', KEYS[2]) == 1 then return 2 end
redis.call('HINCRBY', KEYS[1], 'fence', 1)
redis.call('HSET', KEYS[1],
  'status', 'failed',
  'updated_at_ns', ARGV[1],
  'expires_at_ns', ARGV[2],
  'error', ARGV[3])
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[4]))
return 1
`)
)

func (s *RedisStore) Create(job *ScheduledJob) error {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	if s.maxPendingJobs > 0 {
		count, err := s.countPendingByOrg(ctx, job.OrgID)
		if err != nil {
			return err
		}
		if count >= s.maxPendingJobs {
			return ErrOrgLimitExceeded
		}
	}

	c := cloneJob(job)
	now := time.Now().UTC()
	if c.CreatedAt.IsZero() {
		c.CreatedAt = now
	}
	if c.UpdatedAt.IsZero() {
		c.UpdatedAt = now
	}
	payload, err := encodeStoredJob(c)
	if err != nil {
		return &StoreError{Op: "create"}
	}
	ttlMs := msAtLeastOne(s.ttlForJob(c, now))

	var created int64
	err = s.do("create", func(rdb redis.UniversalClient) error {
		var err error
		created, err = createJobScript.Run(ctx, rdb, []string{s.jobKey(c.ID)},
			c.Status, c.Principal, c.OrgID,
			formatNanos(c.ScheduledAt), formatNanos(c.CreatedAt),
			formatNanos(c.UpdatedAt), formatNanos(c.ExpiresAt),
			c.Error, payload, ttlMs).Int64()
		return err
	})
	if err != nil {
		return err
	}
	if created == 0 {
		return &StoreError{Op: "create"}
	}

	createdScore := float64(c.CreatedAt.UnixMilli())
	err = s.do("create", func(rdb redis.UniversalClient) error {
		_, err := rdb.Pipelined(ctx, func(pipe redis.Pipeliner) error {
			if c.Principal != "" {
				pipe.ZAdd(ctx, s.principalKey(c.Principal), redis.Z{Score: createdScore, Member: c.ID})
			}
			pipe.ZAdd(ctx, s.orgKey(c.OrgID), redis.Z{Score: createdScore, Member: c.ID})
			if c.Status == StatusPending {
				pipe.ZAdd(ctx, s.dueKey(), redis.Z{Score: float64(c.ScheduledAt.UnixMilli()), Member: c.ID})
				pipe.SAdd(ctx, s.orgPendingKey(c.OrgID), c.ID)
			} else if c.Status == StatusRunning {
				pipe.SAdd(ctx, s.runningKey(), c.ID)
			}
			return nil
		})
		return err
	})
	if err != nil {
		// An index pipeline can partially succeed before its deadline.
		// Give cleanup its own deadline even when the create context expired.
		cleanup, stop := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
		defer stop()
		_ = s.do("create rollback", func(rdb redis.UniversalClient) error {
			_, cleanupErr := rdb.Pipelined(cleanup, func(pipe redis.Pipeliner) error {
				pipe.Del(cleanup, s.jobKey(c.ID))
				s.removeIndexes(cleanup, pipe, c)
				return nil
			})
			return cleanupErr
		})
		return err
	}
	return nil
}

func (s *RedisStore) getJob(ctx context.Context, id string) (*ScheduledJob, error) {
	var fields map[string]string
	err := s.do("get", func(rdb redis.UniversalClient) error {
		var err error
		fields, err = rdb.HGetAll(ctx, s.jobKey(id)).Result()
		return err
	})
	if err != nil {
		return nil, err
	}
	if len(fields) == 0 {
		return nil, ErrJobNotFound
	}
	job, err := decodeStoredJob(fields)
	if err != nil {
		return nil, &StoreError{Op: "get"}
	}
	return job, nil
}

func (s *RedisStore) Get(id string) (*ScheduledJob, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()
	return s.getJob(ctx, id)
}

// GetForOrg returns the job only when it belongs to orgID, and ErrJobNotFound
// otherwise so a job id from another org reveals nothing. An orgID of "" is the
// no-org tenant (single-tenant or org-less keys), not a wildcard.
func (s *RedisStore) GetForOrg(id, orgID string) (*ScheduledJob, error) {
	job, err := s.Get(id)
	if err != nil {
		return nil, err
	}
	if job.OrgID != orgID {
		return nil, ErrJobNotFound
	}
	return job, nil
}

func (s *RedisStore) GetForPrincipal(id, principal string) (*ScheduledJob, error) {
	if principal == "" {
		return nil, ErrJobNotFound
	}
	job, err := s.Get(id)
	if err != nil {
		return nil, err
	}
	if !ownedBy(job, principal) {
		return nil, ErrJobNotFound
	}
	return job, nil
}

func (s *RedisStore) CancelForPrincipal(id, principal string) (*ScheduledJob, error) {
	if principal == "" {
		return nil, ErrJobNotFound
	}
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	now := time.Now().UTC()
	ttl := s.getResultTTL()
	expiresAt := now.Add(ttl)

	var res int64
	err := s.do("cancel", func(rdb redis.UniversalClient) error {
		var err error
		res, err = cancelForPrincipalScript.Run(ctx, rdb, []string{s.jobKey(id)},
			principal, formatNanos(now), formatNanos(expiresAt), msAtLeastOne(ttl)).Int64()
		return err
	})
	if err != nil {
		return nil, err
	}
	if res == -1 {
		return nil, ErrJobNotFound
	}
	job, err := s.getJob(ctx, id)
	if err != nil {
		return nil, err
	}
	if res == 0 {
		return job, ErrJobNotCancellable
	}
	_ = s.do("cancel index", func(rdb redis.UniversalClient) error {
		_, err := rdb.Pipelined(ctx, func(pipe redis.Pipeliner) error {
			pipe.ZRem(ctx, s.dueKey(), id)
			pipe.SRem(ctx, s.orgPendingKey(job.OrgID), id)
			return nil
		})
		return err
	})
	return job, nil
}

func (s *RedisStore) Update(job *ScheduledJob) error {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	c := cloneJob(job)
	now := time.Now().UTC()
	c.UpdatedAt = now
	payload, err := encodeStoredJob(c)
	if err != nil {
		return &StoreError{Op: "update"}
	}
	ttlMs := msAtLeastOne(s.ttlForJob(c, now))

	var updated int64
	err = s.do("update", func(rdb redis.UniversalClient) error {
		var err error
		updated, err = updateJobScript.Run(ctx, rdb, []string{s.jobKey(c.ID)},
			c.Status, c.Principal, c.OrgID,
			formatNanos(c.ScheduledAt), formatNanos(c.CreatedAt),
			formatNanos(c.UpdatedAt), formatNanos(c.ExpiresAt),
			c.Error, payload, ttlMs).Int64()
		return err
	})
	if err != nil {
		return err
	}
	if updated == 0 {
		return ErrJobNotFound
	}
	s.syncStatusIndexes(ctx, c)
	return nil
}

func (s *RedisStore) syncStatusIndexes(ctx context.Context, job *ScheduledJob) {
	_ = s.do("index", func(rdb redis.UniversalClient) error {
		_, err := rdb.Pipelined(ctx, func(pipe redis.Pipeliner) error {
			switch job.Status {
			case StatusPending:
				// Remove from running before re-adding to due so another replica
				// claiming the retry cannot have its running entry cleared.
				pipe.SRem(ctx, s.runningKey(), job.ID)
				pipe.ZAdd(ctx, s.dueKey(), redis.Z{Score: float64(job.ScheduledAt.UnixMilli()), Member: job.ID})
				pipe.SAdd(ctx, s.orgPendingKey(job.OrgID), job.ID)
			case StatusRunning:
				pipe.SAdd(ctx, s.runningKey(), job.ID)
				pipe.ZRem(ctx, s.dueKey(), job.ID)
				pipe.SRem(ctx, s.orgPendingKey(job.OrgID), job.ID)
			default:
				pipe.ZRem(ctx, s.dueKey(), job.ID)
				pipe.SRem(ctx, s.orgPendingKey(job.OrgID), job.ID)
				pipe.SRem(ctx, s.runningKey(), job.ID)
			}
			return nil
		})
		return err
	})
}

func (s *RedisStore) Delete(id string) error {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	job, err := s.getJob(ctx, id)
	if err != nil {
		return err
	}
	var removed int64
	err = s.do("delete", func(rdb redis.UniversalClient) error {
		var err error
		removed, err = rdb.Del(ctx, s.jobKey(id), s.leaseKey(id)).Result()
		return err
	})
	if err != nil {
		return err
	}
	if removed == 0 {
		return ErrJobNotFound
	}
	_ = s.do("delete index", func(rdb redis.UniversalClient) error {
		_, err := rdb.Pipelined(ctx, func(pipe redis.Pipeliner) error {
			s.removeIndexes(ctx, pipe, job)
			return nil
		})
		return err
	})
	return nil
}

func (s *RedisStore) removeIndexes(ctx context.Context, pipe redis.Pipeliner, job *ScheduledJob) {
	pipe.ZRem(ctx, s.dueKey(), job.ID)
	pipe.SRem(ctx, s.runningKey(), job.ID)
	pipe.ZRem(ctx, s.orgKey(job.OrgID), job.ID)
	pipe.SRem(ctx, s.orgPendingKey(job.OrgID), job.ID)
	if job.Principal != "" {
		pipe.ZRem(ctx, s.principalKey(job.Principal), job.ID)
	}
}

func (s *RedisStore) listFromIndex(ctx context.Context, indexKey string, match func(*ScheduledJob) bool, status string, limit int) ([]*ScheduledJob, error) {
	var ids []string
	err := s.do("list", func(rdb redis.UniversalClient) error {
		var err error
		ids, err = rdb.ZRevRange(ctx, indexKey, 0, -1).Result()
		return err
	})
	if err != nil {
		return nil, err
	}
	if len(ids) == 0 {
		return nil, nil
	}

	cmds := make([]*redis.MapStringStringCmd, len(ids))
	err = s.do("list", func(rdb redis.UniversalClient) error {
		_, err := rdb.Pipelined(ctx, func(pipe redis.Pipeliner) error {
			for i, id := range ids {
				cmds[i] = pipe.HGetAll(ctx, s.jobKey(id))
			}
			return nil
		})
		return err
	})
	if err != nil {
		return nil, err
	}

	var results []*ScheduledJob
	var stale []any
	for i, cmd := range cmds {
		fields, err := cmd.Result()
		if err != nil || len(fields) == 0 {
			stale = append(stale, ids[i])
			continue
		}
		job, err := decodeStoredJob(fields)
		if err != nil {
			continue
		}
		if !match(job) {
			continue
		}
		if status != "" && job.Status != status {
			continue
		}
		results = append(results, job)
	}
	if len(stale) > 0 {
		_ = s.do("list prune", func(rdb redis.UniversalClient) error {
			return rdb.ZRem(ctx, indexKey, stale...).Err()
		})
	}

	sort.Slice(results, func(i, k int) bool {
		return results[i].CreatedAt.After(results[k].CreatedAt)
	})
	if limit > 0 && len(results) > limit {
		results = results[:limit]
	}
	return results, nil
}

func (s *RedisStore) ListByPrincipal(principal string, status string, limit int) ([]*ScheduledJob, error) {
	if principal == "" {
		return nil, nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()
	return s.listFromIndex(ctx, s.principalKey(principal), func(j *ScheduledJob) bool {
		return ownedBy(j, principal)
	}, status, limit)
}

func (s *RedisStore) ListByOrg(orgID string, status string, limit int) ([]*ScheduledJob, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()
	return s.listFromIndex(ctx, s.orgKey(orgID), func(j *ScheduledJob) bool {
		return j.OrgID == orgID
	}, status, limit)
}

func (s *RedisStore) GetDueJobs(now time.Time, limit int) ([]*ScheduledJob, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var ids []string
	err := s.do("due", func(rdb redis.UniversalClient) error {
		var err error
		ids, err = rdb.ZRangeByScore(ctx, s.dueKey(), &redis.ZRangeBy{
			Min: "-inf",
			Max: strconv.FormatInt(now.UnixMilli(), 10),
		}).Result()
		return err
	})
	if err != nil {
		return nil, err
	}
	if len(ids) == 0 {
		return nil, nil
	}

	cmds := make([]*redis.MapStringStringCmd, len(ids))
	err = s.do("due", func(rdb redis.UniversalClient) error {
		_, err := rdb.Pipelined(ctx, func(pipe redis.Pipeliner) error {
			for i, id := range ids {
				cmds[i] = pipe.HGetAll(ctx, s.jobKey(id))
			}
			return nil
		})
		return err
	})
	if err != nil {
		return nil, err
	}

	var due []*ScheduledJob
	var removeFromDue []any
	var recoverRunning []any
	for i, cmd := range cmds {
		fields, err := cmd.Result()
		if err != nil || len(fields) == 0 {
			removeFromDue = append(removeFromDue, ids[i])
			continue
		}
		job, err := decodeStoredJob(fields)
		if err != nil {
			continue
		}
		if job.Status == StatusRunning {
			// Crash-recovery: if a replica stopped between claimLeaseScript and
			// updating secondary indexes, record the job in running before
			// removing it from due so ReapExpiredLeases can reap it.
			recoverRunning = append(recoverRunning, ids[i])
			removeFromDue = append(removeFromDue, ids[i])
			continue
		}
		if job.Status != StatusPending {
			removeFromDue = append(removeFromDue, ids[i])
			continue
		}
		if !job.ScheduledAt.After(now) {
			due = append(due, job)
		}
	}
	if len(recoverRunning) > 0 {
		_ = s.do("due recover", func(rdb redis.UniversalClient) error {
			return rdb.SAdd(ctx, s.runningKey(), recoverRunning...).Err()
		})
	}
	if len(removeFromDue) > 0 {
		_ = s.do("due prune", func(rdb redis.UniversalClient) error {
			return rdb.ZRem(ctx, s.dueKey(), removeFromDue...).Err()
		})
	}

	sort.Slice(due, func(i, k int) bool {
		return due[i].ScheduledAt.Before(due[k].ScheduledAt)
	})
	if limit > 0 && len(due) > limit {
		due = due[:limit]
	}
	return due, nil
}

// Claim implements Store by claiming a lease for a local owner. Multi-replica
// schedulers call ClaimLease directly via the LeaseStore interface.
func (s *RedisStore) Claim(id string) (*ScheduledJob, bool) {
	job, _, ok, err := s.ClaimLease(id, "local", defaultLeaseTTL)
	if err != nil || !ok {
		return nil, false
	}
	return job, true
}

func (s *RedisStore) ClaimLease(id, owner string, ttl time.Duration) (*ScheduledJob, Lease, bool, error) {
	if ttl < minLeaseTTL {
		ttl = minLeaseTTL
	}
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	now := time.Now().UTC()
	var out []any
	err := s.do("claim", func(rdb redis.UniversalClient) error {
		var err error
		out, err = claimLeaseScript.Run(ctx, rdb, []string{s.jobKey(id), s.leaseKey(id)},
			owner, formatNanos(now), msAtLeastOne(ttl), msAtLeastOne(s.activeRunningTTL())).Slice()
		return err
	})
	if err != nil {
		return nil, Lease{}, false, err
	}
	if len(out) < 9 {
		return nil, Lease{}, false, nil
	}

	fence, err := strconv.ParseInt(fmt.Sprint(out[0]), 10, 64)
	if err != nil || fence <= 0 {
		return nil, Lease{}, false, &StoreError{Op: "claim"}
	}
	fields := map[string]string{
		"status":          StatusRunning,
		"principal":       fmt.Sprint(out[1]),
		"org_id":          fmt.Sprint(out[2]),
		"scheduled_at_ns": fmt.Sprint(out[3]),
		"created_at_ns":   fmt.Sprint(out[4]),
		"updated_at_ns":   fmt.Sprint(out[5]),
		"expires_at_ns":   fmt.Sprint(out[6]),
		"error":           fmt.Sprint(out[7]),
		"payload":         fmt.Sprint(out[8]),
	}
	job, err := decodeStoredJob(fields)
	if err != nil {
		return nil, Lease{}, false, &StoreError{Op: "claim"}
	}
	// Record in running BEFORE removing from due so a crash between the Lua
	// claim and index updates can never hide a running job from the reaper.
	_ = s.do("claim index", func(rdb redis.UniversalClient) error {
		if err := rdb.SAdd(ctx, s.runningKey(), id).Err(); err != nil {
			return err
		}
		_, err := rdb.Pipelined(ctx, func(pipe redis.Pipeliner) error {
			pipe.ZRem(ctx, s.dueKey(), id)
			pipe.SRem(ctx, s.orgPendingKey(job.OrgID), id)
			return nil
		})
		return err
	})
	return job, Lease{ID: id, Owner: owner, Fence: fence}, true, nil
}

func (s *RedisStore) RenewLease(lease Lease, ttl time.Duration) error {
	if ttl < minLeaseTTL {
		ttl = minLeaseTTL
	}
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var ok int64
	err := s.do("renew", func(rdb redis.UniversalClient) error {
		var err error
		ok, err = renewLeaseScript.Run(ctx, rdb, []string{s.leaseKey(lease.ID), s.jobKey(lease.ID)},
			s.leaseToken(lease), msAtLeastOne(ttl), msAtLeastOne(s.activeRunningTTL())).Int64()
		return err
	})
	if err != nil {
		return err
	}
	if ok != 1 {
		return ErrLeaseLost
	}
	return nil
}

func (s *RedisStore) FinishLease(lease Lease, job *ScheduledJob) error {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	c := cloneJob(job)
	now := time.Now().UTC()
	c.UpdatedAt = now
	payload, err := encodeStoredJob(c)
	if err != nil {
		return &StoreError{Op: "finish"}
	}
	ttlMs := msAtLeastOne(s.ttlForJob(c, now))

	var res int64
	err = s.do("finish", func(rdb redis.UniversalClient) error {
		var err error
		res, err = finishLeaseScript.Run(ctx, rdb, []string{s.leaseKey(lease.ID), s.jobKey(lease.ID)},
			s.leaseToken(lease), c.Status,
			formatNanos(c.ScheduledAt), formatNanos(c.UpdatedAt),
			formatNanos(c.ExpiresAt), c.Error, payload, ttlMs).Int64()
		return err
	})
	if err != nil {
		return err
	}
	switch res {
	case -1:
		return ErrLeaseLost
	case -2:
		return ErrJobNotFound
	}
	s.syncStatusIndexes(ctx, c)
	return nil
}

func (s *RedisStore) ReapExpiredLeases(now time.Time) (int, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var ids []string
	err := s.do("reap", func(rdb redis.UniversalClient) error {
		var err error
		ids, err = rdb.SMembers(ctx, s.runningKey()).Result()
		return err
	})
	if err != nil {
		return 0, err
	}
	if len(ids) == 0 {
		return 0, nil
	}

	nowUTC := now.UTC()
	ttl := s.getResultTTL()
	expiresAt := nowUTC.Add(ttl)
	ttlMs := msAtLeastOne(ttl)

	reaped := 0
	var removeRunning []any
	for _, id := range ids {
		var res int64
		err := s.do("reap", func(rdb redis.UniversalClient) error {
			var err error
			res, err = reapExpiredLeaseScript.Run(ctx, rdb, []string{s.jobKey(id), s.leaseKey(id)},
				formatNanos(nowUTC), formatNanos(expiresAt), interruptedJobMessage, ttlMs).Int64()
			return err
		})
		if err != nil {
			continue
		}
		switch res {
		case -2:
			// Job transitioned back to pending for a retry while still listed
			// in running. Never delete a pending retry from due; if it is
			// missing from due (e.g. a crash right after finishLeaseScript),
			// restore its pending indexes with SRem(running) before ZAdd(due).
			var inDue bool
			checkErr := s.do("reap check due", func(rdb redis.UniversalClient) error {
				_, err := rdb.ZScore(ctx, s.dueKey(), id).Result()
				if errors.Is(err, redis.Nil) {
					return nil
				}
				if err != nil {
					return err
				}
				inDue = true
				return nil
			})
			if checkErr == nil && !inDue {
				if job, getErr := s.getJob(ctx, id); getErr == nil && job.Status == StatusPending {
					s.syncStatusIndexes(ctx, job)
				}
			}
		case -1, 0:
			removeRunning = append(removeRunning, id)
		case 1:
			reaped++
			removeRunning = append(removeRunning, id)
		}
	}
	if len(removeRunning) > 0 {
		_ = s.do("reap prune", func(rdb redis.UniversalClient) error {
			_, err := rdb.Pipelined(ctx, func(pipe redis.Pipeliner) error {
				pipe.SRem(ctx, s.runningKey(), removeRunning...)
				pipe.ZRem(ctx, s.dueKey(), removeRunning...)
				return nil
			})
			return err
		})
	}
	return reaped, nil
}

func (s *RedisStore) countPendingByOrg(ctx context.Context, orgID string) (int, error) {
	var ids []string
	err := s.do("count", func(rdb redis.UniversalClient) error {
		var err error
		ids, err = rdb.SMembers(ctx, s.orgPendingKey(orgID)).Result()
		return err
	})
	if err != nil {
		return 0, err
	}
	if len(ids) == 0 {
		return 0, nil
	}

	cmds := make([]*redis.StringCmd, len(ids))
	err = s.do("count", func(rdb redis.UniversalClient) error {
		_, err := rdb.Pipelined(ctx, func(pipe redis.Pipeliner) error {
			for i, id := range ids {
				cmds[i] = pipe.HGet(ctx, s.jobKey(id), "status")
			}
			return nil
		})
		// A missing job is reported both here and on its own HGET. Inspect
		// every command so a missing job cannot hide a different read error.
		if errors.Is(err, redis.Nil) {
			for _, cmd := range cmds {
				if readErr := cmd.Err(); readErr != nil && !errors.Is(readErr, redis.Nil) {
					return readErr
				}
			}
			return nil
		}
		return err
	})
	if err != nil {
		return 0, err
	}

	count := 0
	var stale []any
	for i, cmd := range cmds {
		status, err := cmd.Result()
		if err == nil && status == StatusPending {
			count++
		} else {
			stale = append(stale, ids[i])
		}
	}
	if len(stale) > 0 {
		_ = s.do("count prune", func(rdb redis.UniversalClient) error {
			return rdb.SRem(ctx, s.orgPendingKey(orgID), stale...).Err()
		})
	}
	return count, nil
}

func (s *RedisStore) CountPendingByOrg(orgID string) int {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()
	count, err := s.countPendingByOrg(ctx, orgID)
	if err != nil {
		return 0
	}
	return count
}

func (s *RedisStore) GarbageCollect(now time.Time) {
	_, _ = s.ReapExpiredLeases(now)
}
