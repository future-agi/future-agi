package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"sync"
	"sync/atomic"
	"time"

	"github.com/redis/go-redis/v9"
)

type DurableOpKind string

const (
	OpSettle             DurableOpKind = "settle"
	OpVoid               DurableOpKind = "void"
	defaultOutboxKey                   = "mcp:billing:durable_outbox"
	defaultFlushBatchMax               = 256
)

type PendingBillingOp struct {
	HoldID       string        `json:"hold_id"`
	OrgID        string        `json:"org_id"`
	KeyID        string        `json:"key_id,omitempty"`
	RequestID    string        `json:"request_id,omitempty"`
	ServerID     string        `json:"server_id,omitempty"`
	ToolName     string        `json:"tool_name,omitempty"`
	Op           DurableOpKind `json:"op"`
	BilledMicros int64         `json:"billed_micros"`
	Units        int64         `json:"units"`
	Attempts     int           `json:"attempts"`
	CreatedAt    time.Time     `json:"created_at"`
	LastError    string        `json:"last_error,omitempty"`
}

type BillingLedgerClient interface {
	Settle(ctx context.Context, orgID, holdID string, billedMicros int64) error
	Void(ctx context.Context, orgID, holdID string) error
}

type DurableOutboxStore interface {
	Put(ctx context.Context, id string, raw []byte) error
	Delete(ctx context.Context, id string) error
	List(ctx context.Context, limit int) (map[string][]byte, error)
}

type RedisOutboxStore struct {
	rdb redis.Cmdable
	key string
}

func NewRedisOutboxStore(rdb redis.Cmdable, key string) *RedisOutboxStore {
	if key == "" {
		key = defaultOutboxKey
	}
	return &RedisOutboxStore{rdb: rdb, key: key}
}

func (s *RedisOutboxStore) Put(ctx context.Context, id string, raw []byte) error {
	return s.rdb.HSet(ctx, s.key, id, raw).Err()
}

func (s *RedisOutboxStore) Delete(ctx context.Context, id string) error {
	return s.rdb.HDel(ctx, s.key, id).Err()
}

func (s *RedisOutboxStore) List(ctx context.Context, limit int) (map[string][]byte, error) {
	if limit <= 0 {
		limit = defaultFlushBatchMax
	}
	out := make(map[string][]byte)
	var cursor uint64
	for len(out) < limit {
		keys, next, err := s.rdb.HScan(ctx, s.key, cursor, "*", int64(limit)).Result()
		if err != nil {
			return nil, err
		}
		for i := 0; i+1 < len(keys) && len(out) < limit; i += 2 {
			out[keys[i]] = []byte(keys[i+1])
		}
		cursor = next
		if cursor == 0 {
			break
		}
	}
	return out, nil
}

type MemoryOutboxStore struct {
	mu    sync.RWMutex
	items map[string][]byte
}

func NewMemoryOutboxStore() *MemoryOutboxStore {
	return &MemoryOutboxStore{items: make(map[string][]byte)}
}

func (s *MemoryOutboxStore) Put(_ context.Context, id string, raw []byte) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	cp := make([]byte, len(raw))
	copy(cp, raw)
	s.items[id] = cp
	return nil
}

func (s *MemoryOutboxStore) Delete(_ context.Context, id string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	delete(s.items, id)
	return nil
}

func (s *MemoryOutboxStore) List(_ context.Context, limit int) (map[string][]byte, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	if limit <= 0 {
		limit = defaultFlushBatchMax
	}
	out := make(map[string][]byte, len(s.items))
	for k, v := range s.items {
		if len(out) >= limit {
			break
		}
		cp := make([]byte, len(v))
		copy(cp, v)
		out[k] = cp
	}
	return out, nil
}

type DurableBillingOutbox struct {
	ledger         BillingLedgerClient
	store          DurableOutboxStore
	log            *slog.Logger
	settleFailures atomic.Int64
	voidFailures   atomic.Int64
	recoveredOps   atomic.Int64
}

func NewDurableBillingOutbox(ledger BillingLedgerClient, store DurableOutboxStore, log *slog.Logger) *DurableBillingOutbox {
	if store == nil {
		store = NewMemoryOutboxStore()
	}
	if log == nil {
		log = slog.Default()
	}
	return &DurableBillingOutbox{ledger: ledger, store: store, log: log}
}

func (o *DurableBillingOutbox) SettleOrQueue(ctx context.Context, op PendingBillingOp) error {
	op.Op = OpSettle
	if op.Units <= 0 {
		op.Units = 1
	}
	if op.CreatedAt.IsZero() {
		op.CreatedAt = time.Now().UTC()
	}
	err := o.ledger.Settle(ctx, op.OrgID, op.HoldID, op.BilledMicros)
	if err == nil {
		_ = o.store.Delete(ctx, op.HoldID)
		return nil
	}
	o.settleFailures.Add(1)
	op.Attempts++
	op.LastError = err.Error()
	raw, mErr := json.Marshal(op)
	if mErr != nil {
		return fmt.Errorf("marshal pending settle: %w", mErr)
	}
	if pErr := o.store.Put(ctx, op.HoldID, raw); pErr != nil {
		o.log.Error("mcp_billing_settle_persist_failed", "org_id", op.OrgID, "hold_id", op.HoldID, "err", pErr)
		return errors.Join(err, pErr)
	}
	o.log.Error("mcp_billing_settle_queued_durable",
		"org_id", op.OrgID, "hold_id", op.HoldID, "billed_micros", op.BilledMicros, "units", op.Units, "err", err)
	return err
}

func (o *DurableBillingOutbox) VoidOrQueue(ctx context.Context, op PendingBillingOp) error {
	op.Op = OpVoid
	if op.CreatedAt.IsZero() {
		op.CreatedAt = time.Now().UTC()
	}
	err := o.ledger.Void(ctx, op.OrgID, op.HoldID)
	if err == nil {
		_ = o.store.Delete(ctx, op.HoldID)
		return nil
	}
	o.voidFailures.Add(1)
	op.Attempts++
	op.LastError = err.Error()
	raw, mErr := json.Marshal(op)
	if mErr != nil {
		return fmt.Errorf("marshal pending void: %w", mErr)
	}
	if pErr := o.store.Put(ctx, op.HoldID, raw); pErr != nil {
		o.log.Error("mcp_billing_void_persist_failed", "org_id", op.OrgID, "hold_id", op.HoldID, "err", pErr)
		return errors.Join(err, pErr)
	}
	o.log.Error("mcp_billing_void_queued_durable", "org_id", op.OrgID, "hold_id", op.HoldID, "err", err)
	return err
}

func (o *DurableBillingOutbox) FlushPending(ctx context.Context, maxBatch int) (int, error) {
	items, err := o.store.List(ctx, maxBatch)
	if err != nil {
		return 0, err
	}
	remaining := 0
	for id, raw := range items {
		var op PendingBillingOp
		if uErr := json.Unmarshal(raw, &op); uErr != nil {
			o.log.Error("mcp_billing_outbox_corrupt_entry", "id", id, "err", uErr)
			remaining++
			continue
		}
		var execErr error
		if op.Op == OpVoid {
			execErr = o.ledger.Void(ctx, op.OrgID, op.HoldID)
		} else {
			execErr = o.ledger.Settle(ctx, op.OrgID, op.HoldID, op.BilledMicros)
		}
		if execErr == nil {
			_ = o.store.Delete(ctx, id)
			o.recoveredOps.Add(1)
			continue
		}
		op.Attempts++
		op.LastError = execErr.Error()
		if updated, mErr := json.Marshal(op); mErr == nil {
			_ = o.store.Put(ctx, id, updated)
		}
		remaining++
	}
	return remaining, nil
}

func (o *DurableBillingOutbox) MetricsSnapshot() (settleFailures, voidFailures, recovered int64) {
	return o.settleFailures.Load(), o.voidFailures.Load(), o.recoveredOps.Load()
}

type SharedKeyBudgetStore struct {
	rdb       redis.Cmdable
	mu        sync.Mutex
	committed map[string]int64
	holds     map[string]map[string]int64
}

var reserveKeyBudgetLua = redis.NewScript(`
local spentKey = KEYS[1]
local holdsKey = KEYS[2]
local holdID = ARGV[1]
local amount = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local ttlSec = tonumber(ARGV[4])

local spent = tonumber(redis.call('GET', spentKey) or '0')
local existing = redis.call('HVALS', holdsKey)
local inFlight = 0
for i = 1, #existing do
  inFlight = inFlight + (tonumber(existing[i]) or 0)
end
if (spent + inFlight + amount) > limit then
  return 0
end
redis.call('HSET', holdsKey, holdID, tostring(amount))
redis.call('EXPIRE', holdsKey, ttlSec)
return 1
`)

func NewSharedKeyBudgetStore(rdb redis.Cmdable) *SharedKeyBudgetStore {
	return &SharedKeyBudgetStore{
		rdb:       rdb,
		committed: make(map[string]int64),
		holds:     make(map[string]map[string]int64),
	}
}

func (s *SharedKeyBudgetStore) Reserve(ctx context.Context, scopeKey, holdID string, amountMicros, limitMicros int64, ttl time.Duration) (bool, error) {
	if amountMicros <= 0 {
		return true, nil
	}
	if s.rdb != nil {
		ttlSec := int64(ttl.Seconds())
		if ttlSec < 30 {
			ttlSec = 120
		}
		res, err := reserveKeyBudgetLua.Run(
			ctx, s.rdb,
			[]string{"mcp:keybudget:spent:" + scopeKey, "mcp:keybudget:holds:" + scopeKey},
			holdID, amountMicros, limitMicros, ttlSec,
		).Int()
		if err != nil {
			return false, err
		}
		return res == 1, nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	inFlight := int64(0)
	for _, v := range s.holds[scopeKey] {
		inFlight += v
	}
	if s.committed[scopeKey]+inFlight+amountMicros > limitMicros {
		return false, nil
	}
	if s.holds[scopeKey] == nil {
		s.holds[scopeKey] = make(map[string]int64)
	}
	s.holds[scopeKey][holdID] = amountMicros
	return true, nil
}

func (s *SharedKeyBudgetStore) Settle(ctx context.Context, scopeKey, holdID string, actualMicros int64) error {
	if s.rdb != nil {
		pipe := s.rdb.Pipeline()
		pipe.HDel(ctx, "mcp:keybudget:holds:"+scopeKey, holdID)
		if actualMicros > 0 {
			pipe.IncrBy(ctx, "mcp:keybudget:spent:"+scopeKey, actualMicros)
		}
		_, err := pipe.Exec(ctx)
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if m := s.holds[scopeKey]; m != nil {
		delete(m, holdID)
	}
	if actualMicros > 0 {
		s.committed[scopeKey] += actualMicros
	}
	return nil
}

func (s *SharedKeyBudgetStore) Release(ctx context.Context, scopeKey, holdID string) error {
	if s.rdb != nil {
		return s.rdb.HDel(ctx, "mcp:keybudget:holds:"+scopeKey, holdID).Err()
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if m := s.holds[scopeKey]; m != nil {
		delete(m, holdID)
	}
	return nil
}
