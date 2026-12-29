package a2a

import (
	"context"
	"encoding/json"
	"errors"
	"strconv"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

const (
	defaultRedisOpTimeout = 5 * time.Second
	defaultTaskTTL        = 1 * time.Hour
	defaultLeaseTTL       = 30 * time.Second
	minLeaseTTL           = 50 * time.Millisecond
)

// DefaultMaxPayloadBytes is the per-object serialized payload size limit for
// the shared Redis A2A task store (4 MiB, well below the 50 MB request body limit).
const DefaultMaxPayloadBytes = 4 << 20

// ErrPayloadTooLarge is returned when a serialized A2A task exceeds the shared
// A2A task store's per-object size limit.
var ErrPayloadTooLarge = errors.New("a2a task payload exceeds shared store limit")

// ErrLeaseLost is returned when a leased A2A worker tries to publish a task
// result after its lease has expired or been revoked.
var ErrLeaseLost = errors.New("a2a task store: worker lease lost or expired")

// StoreError reports a shared A2A task-store backend failure without naming
// Redis keys, task IDs, task contents, or raw backend error text.
type StoreError struct {
	Op          string
	CircuitOpen bool
}

func (e *StoreError) Error() string {
	if e.CircuitOpen {
		return "a2a task store " + e.Op + ": redis unavailable (circuit open)"
	}
	return "a2a task store " + e.Op + ": redis operation failed"
}

type taskLease struct {
	TaskID string
	Owner  string
	Fence  int64
}

func (l taskLease) token() string {
	if l.Fence <= 0 {
		return ""
	}
	return l.Owner + ":" + strconv.FormatInt(l.Fence, 10)
}

// redisTaskStore persists A2A tasks in Redis with fenced leases for
// returnImmediately workers and pub/sub cancellation across replicas:
//
//	{id}:task   hash    state, fence, payload (JSON Task)
//	{id}:lease  string  "owner:fence" with PX TTL
//	cancel      pubsub  channel carrying canceled task IDs
type redisTaskStore struct {
	client          *redisstate.Client
	prefix          string
	ttl             time.Duration
	maxPayloadBytes int
	exec            func(fn func(rdb redis.UniversalClient) error) error
}

func newRedisTaskStore(client *redisstate.Client, prefix string) *redisTaskStore {
	if prefix == "" {
		prefix = "agentcc:a2a:v1:"
	}
	r := &redisTaskStore{
		client:          client,
		prefix:          prefix,
		ttl:             defaultTaskTTL,
		maxPayloadBytes: DefaultMaxPayloadBytes,
	}
	if client != nil {
		r.exec = client.Do
	}
	return r
}

func (r *redisTaskStore) taskKey(id string) string  { return r.prefix + "{" + id + "}:task" }
func (r *redisTaskStore) leaseKey(id string) string { return r.prefix + "{" + id + "}:lease" }
func (r *redisTaskStore) cancelChannel() string     { return r.prefix + "cancel" }

func (r *redisTaskStore) do(op string, fn func(rdb redis.UniversalClient) error) error {
	if r.exec == nil {
		return &StoreError{Op: op}
	}
	if err := r.exec(fn); err != nil {
		return &StoreError{Op: op, CircuitOpen: errors.Is(err, redisstate.ErrCircuitOpen)}
	}
	return nil
}

func (r *redisTaskStore) ttlMs() int64 {
	ms := r.ttl.Milliseconds()
	if r.ttl > 0 && ms <= 0 {
		ms = 1
	}
	return ms
}

var (
	a2aStoreScript = redis.NewScript(`
redis.call('HSET', KEYS[1], 'state', ARGV[1], 'payload', ARGV[2], 'owner_org', ARGV[4], 'owner_key', ARGV[5])
local ttl = tonumber(ARGV[3])
if ttl > 0 then
  redis.call('PEXPIRE', KEYS[1], ttl)
end
return 1
`)
	a2aClaimScript = redis.NewScript(`
local fence = redis.call('HINCRBY', KEYS[1], 'fence', 1)
redis.call('HSET', KEYS[1], 'state', ARGV[1], 'payload', ARGV[2], 'owner_org', ARGV[6], 'owner_key', ARGV[7])
local ttl = tonumber(ARGV[3])
if ttl > 0 then
  redis.call('PEXPIRE', KEYS[1], ttl)
end
redis.call('SET', KEYS[2], ARGV[4] .. ':' .. fence, 'PX', tonumber(ARGV[5]))
return fence
`)
	a2aRenewScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
if redis.call('HGET', KEYS[1], 'state') == 'canceled' then return 0 end
if redis.call('GET', KEYS[2]) ~= ARGV[1] then return 0 end
redis.call('PEXPIRE', KEYS[2], tonumber(ARGV[2]))
return 1
`)
	a2aStoreUnlessCanceledScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 1 and redis.call('HGET', KEYS[1], 'state') == 'canceled' then
  if ARGV[4] ~= '' and redis.call('GET', KEYS[2]) == ARGV[4] then
    redis.call('DEL', KEYS[2])
  end
  return 0
end
if ARGV[4] ~= '' then
  if redis.call('GET', KEYS[2]) ~= ARGV[4] then
    return -1
  end
end
redis.call('HSET', KEYS[1], 'state', ARGV[1], 'payload', ARGV[2])
local ttl = tonumber(ARGV[3])
if ttl > 0 then
  redis.call('PEXPIRE', KEYS[1], ttl)
end
if ARGV[4] ~= '' and redis.call('GET', KEYS[2]) == ARGV[4] then
  redis.call('DEL', KEYS[2])
end
return 1
`)
	a2aGetOrFailAbandonedScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return {0, '', '', '', ''} end
local state = redis.call('HGET', KEYS[1], 'state') or ''
local payload = redis.call('HGET', KEYS[1], 'payload') or ''
local owner_org = redis.call('HGET', KEYS[1], 'owner_org') or ''
local owner_key = redis.call('HGET', KEYS[1], 'owner_key') or ''
local fence = tonumber(redis.call('HGET', KEYS[1], 'fence') or '0') or 0
if state == 'working' and fence > 0 and redis.call('EXISTS', KEYS[2]) == 0 then
  redis.call('HSET', KEYS[1], 'state', 'failed')
  return {2, 'failed', payload, owner_org, owner_key}
end
return {1, state, payload, owner_org, owner_key}
`)
	a2aCancelScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return {0, ''} end
local expected_org = ARGV[1]
if expected_org ~= nil then
  local owner_org = redis.call('HGET', KEYS[1], 'owner_org') or ''
  if owner_org ~= expected_org then return {0, ''} end
end
local expected_key = ARGV[2]
if expected_key ~= nil then
  local owner_key = redis.call('HGET', KEYS[1], 'owner_key') or ''
  if owner_key ~= expected_key then return {0, ''} end
end
local state = redis.call('HGET', KEYS[1], 'state') or ''
local payload = redis.call('HGET', KEYS[1], 'payload') or ''
if state == 'completed' then
  return {1, payload}
end
redis.call('HSET', KEYS[1], 'state', 'canceled')
redis.call('DEL', KEYS[2])
return {2, payload}
`)
)

func (r *redisTaskStore) payloadLimit() int {
	if r.maxPayloadBytes > 0 {
		return r.maxPayloadBytes
	}
	return DefaultMaxPayloadBytes
}

func (r *redisTaskStore) store(task *Task) error {
	payload, err := json.Marshal(task)
	if err != nil {
		return &StoreError{Op: "store"}
	}
	if len(payload) > r.payloadLimit() {
		return ErrPayloadTooLarge
	}
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	return r.do("store", func(rdb redis.UniversalClient) error {
		return a2aStoreScript.Run(ctx, rdb,
			[]string{r.taskKey(task.ID)},
			task.Status.State,
			string(payload),
			r.ttlMs(),
			task.owner.OrgID,
			task.owner.KeyID,
		).Err()
	})
}

func (r *redisTaskStore) claimLease(task *Task, owner string, leaseTTL time.Duration) (taskLease, error) {
	if leaseTTL < minLeaseTTL {
		leaseTTL = minLeaseTTL
	}
	payload, err := json.Marshal(task)
	if err != nil {
		return taskLease{}, &StoreError{Op: "claim"}
	}
	if len(payload) > r.payloadLimit() {
		return taskLease{}, ErrPayloadTooLarge
	}
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var fence int64
	if err := r.do("claim", func(rdb redis.UniversalClient) error {
		n, err := a2aClaimScript.Run(ctx, rdb,
			[]string{r.taskKey(task.ID), r.leaseKey(task.ID)},
			task.Status.State,
			string(payload),
			r.ttlMs(),
			owner,
			leaseTTL.Milliseconds(),
			task.owner.OrgID,
			task.owner.KeyID,
		).Int64()
		if err != nil {
			return err
		}
		fence = n
		return nil
	}); err != nil {
		return taskLease{}, err
	}
	return taskLease{TaskID: task.ID, Owner: owner, Fence: fence}, nil
}

func (r *redisTaskStore) renewLease(lease taskLease, leaseTTL time.Duration) (bool, error) {
	if leaseTTL < minLeaseTTL {
		leaseTTL = minLeaseTTL
	}
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var ok bool
	err := r.do("renew", func(rdb redis.UniversalClient) error {
		n, err := a2aRenewScript.Run(ctx, rdb,
			[]string{r.taskKey(lease.TaskID), r.leaseKey(lease.TaskID)},
			lease.token(),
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

func (r *redisTaskStore) storeUnlessCanceled(ctx context.Context, task *Task, lease taskLease, stopRenewal func()) error {
	var payload []byte
	var err error
	answer.InTurn(ctx, 0, func() { payload, err = json.Marshal(task) })
	stopRenewal()
	if err != nil {
		return &StoreError{Op: "store_unless_canceled"}
	}
	if len(payload) > r.payloadLimit() {
		return ErrPayloadTooLarge
	}
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var code int64
	if err := r.do("store_unless_canceled", func(rdb redis.UniversalClient) error {
		n, err := a2aStoreUnlessCanceledScript.Run(ctx, rdb,
			[]string{r.taskKey(task.ID), r.leaseKey(task.ID)},
			task.Status.State,
			string(payload),
			r.ttlMs(),
			lease.token(),
		).Int64()
		if err != nil {
			return err
		}
		code = n
		return nil
	}); err != nil {
		return err
	}
	if code == -1 {
		return ErrLeaseLost
	}
	return nil
}

// get reads a stored task, and decodes it in the turn of the request of ctx.
func (r *redisTaskStore) get(ctx context.Context, id string) (*Task, bool, error) {
	opCtx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var state, payload string
	var owner Caller
	var found bool
	if err := r.do("get", func(rdb redis.UniversalClient) error {
		res, err := a2aGetOrFailAbandonedScript.Run(opCtx, rdb,
			[]string{r.taskKey(id), r.leaseKey(id)},
		).Slice()
		if err != nil {
			return err
		}
		if len(res) < 5 {
			return nil
		}
		code, _ := res[0].(int64)
		if code == 0 {
			return nil
		}
		state, _ = res[1].(string)
		payload, _ = res[2].(string)
		owner.OrgID, _ = res[3].(string)
		owner.KeyID, _ = res[4].(string)
		found = true
		return nil
	}); err != nil || !found {
		return nil, false, err
	}
	task, err := decodeTask(ctx, payload, state)
	if err != nil {
		return nil, false, &StoreError{Op: "get"}
	}
	task.owner = owner
	return task, true, nil
}

func (r *redisTaskStore) cancelTask(id string) (*Task, bool, error) {
	return r.cancelTaskWithOwner(context.Background(), id, nil, nil)
}

func (r *redisTaskStore) cancelTaskForOrg(id, orgID string) (*Task, bool, error) {
	return r.cancelTaskWithOwner(context.Background(), id, &orgID, nil)
}

func (r *redisTaskStore) cancelTaskForCaller(ctx context.Context, id string, caller Caller) (*Task, bool, error) {
	return r.cancelTaskWithOwner(ctx, id, &caller.OrgID, &caller.KeyID)
}

// cancelTaskWithOwner decodes the task in the turn of the request of ctx.
func (r *redisTaskStore) cancelTaskWithOwner(ctx context.Context, id string, orgID, keyID *string) (*Task, bool, error) {
	opCtx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var code int64
	var payload string
	if err := r.do("cancel", func(rdb redis.UniversalClient) error {
		var args []interface{}
		if orgID != nil {
			args = append(args, *orgID)
			if keyID != nil {
				args = append(args, *keyID)
			}
		}
		res, err := a2aCancelScript.Run(opCtx, rdb,
			[]string{r.taskKey(id), r.leaseKey(id)},
			args...,
		).Slice()
		if err != nil {
			return err
		}
		if len(res) >= 1 {
			code, _ = res[0].(int64)
		}
		if len(res) >= 2 {
			payload, _ = res[1].(string)
		}
		return nil
	}); err != nil {
		return nil, false, err
	}

	if code == 0 {
		return nil, false, nil
	}

	stateOverride := ""
	if code == 2 {
		stateOverride = TaskStatusCanceled
		_ = r.do("cancel_publish", func(rdb redis.UniversalClient) error {
			return rdb.Publish(opCtx, r.cancelChannel(), id).Err()
		})
	}

	task, err := decodeTask(ctx, payload, stateOverride)
	if err != nil {
		return nil, false, &StoreError{Op: "cancel_decode"}
	}
	return task, true, nil
}

func decodeTask(ctx context.Context, payload, state string) (*Task, error) {
	var task Task
	if err := answer.Unmarshal(ctx, []byte(payload), &task); err != nil {
		return nil, err
	}
	if state == TaskStatusCanceled {
		task.Status = TaskStatus{
			State:   TaskStatusCanceled,
			Message: []MessagePart{{Type: "text", Text: "Task canceled"}},
		}
	} else if state == TaskStatusFailed && task.Status.State != TaskStatusFailed {
		task.Status = TaskStatus{
			State:   TaskStatusFailed,
			Message: []MessagePart{{Type: "text", Text: "Task interrupted: worker lease expired"}},
		}
	}
	return &task, nil
}

func (r *redisTaskStore) subscribeCancels(ctx context.Context, onCancel func(taskID string)) {
	if r.client == nil {
		<-ctx.Done()
		return
	}
	for {
		if ctx.Err() != nil {
			return
		}
		r.subscribeCancelsOnce(ctx, onCancel)
		select {
		case <-ctx.Done():
			return
		case <-time.After(500 * time.Millisecond):
		}
	}
}

func (r *redisTaskStore) subscribeCancelsOnce(ctx context.Context, onCancel func(taskID string)) {
	sub := r.client.Redis().Subscribe(ctx, r.cancelChannel())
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
