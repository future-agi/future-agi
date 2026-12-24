package redisstate

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"time"

	"github.com/redis/go-redis/v9"
)

var (
	// ErrBalanceAbsent reports that no credit balance key exists in Redis
	// (distinct from a key that explicitly stores zero).
	ErrBalanceAbsent = errors.New("credit balance absent")
	// ErrCreditStoreUnavailable reports that the Redis credit store could not be queried.
	ErrCreditStoreUnavailable = errors.New("credit store unavailable")
)

// CreditStore provides Redis-backed credit balance operations.
// Balances are stored as integer microdollars (1 USD = 1,000,000).
type CreditStore struct {
	client *Client
	prefix string
	now    func() time.Time
}

// NewCreditStore creates a Redis-backed credit store.
func NewCreditStore(client *Client, prefix string) *CreditStore {
	if prefix == "" {
		prefix = "agentcc:credits:"
	}
	return &CreditStore{client: client, prefix: prefix, now: time.Now}
}

func (s *CreditStore) nowTime() time.Time {
	if s.now != nil {
		return s.now()
	}
	return time.Now()
}

func (s *CreditStore) holdKeys(keyID string) (balKey, holdsKey, holdExpKey, settledKey string) {
	base := s.prefix + keyID
	return base, base + ":holds", base + ":holdexp", base + ":settled"
}

// deductScript atomically checks balance >= amount and deducts.
// Returns the new balance, or -1 if insufficient funds.
//
// KEYS[1] = credit key
// ARGV[1] = amount in microdollars to deduct
var deductScript = redis.NewScript(`
local key = KEYS[1]
local amount = tonumber(ARGV[1])
if not amount or amount < 0 then
    return -1
end
local balance = tonumber(redis.call('GET', key) or "0")
if balance <= 0 or balance < amount then
    return -1
end
return redis.call('DECRBY', key, amount)
`)

const keyHoldSweepLua = `
local expired = redis.call('ZRANGEBYSCORE', holdexp_key, '-inf', now_ms, 'LIMIT', 0, 64)
if #expired > 0 then
    local refund = 0
    for i = 1, #expired do
        local hid = expired[i]
        local amt = tonumber(redis.call('HGET', holds_key, hid) or '0')
        if amt > 0 then
            refund = refund + amt
        end
        redis.call('HDEL', holds_key, hid)
        redis.call('ZREM', holdexp_key, hid)
    end
    -- Without a balance the refund would make one that holds nothing else.
    if refund > 0 and redis.call('EXISTS', bal_key) == 1 then
        redis.call('INCRBY', bal_key, refund)
    end
end
`

// keyTopUpScript atomically adds microdollars to an existing key balance.
// It refuses to create a balance when Redis has none (returns {-1, 0}).
// When KEYS[2] is provided, a repeat request with the same idempotency key
// returns the recorded balance without adding again.
var keyTopUpScript = redis.NewScript(`
local bal_key = KEYS[1]
local idem_key = KEYS[2]
local amount = tonumber(ARGV[1])
local ttl_sec = tonumber(ARGV[2])
if not amount or amount <= 0 then
    return {-2, 0}
end
if idem_key and idem_key ~= '' then
    local prev = redis.call('GET', idem_key)
    if prev then
        return {1, tonumber(prev) or 0}
    end
end
if redis.call('EXISTS', bal_key) == 0 then
    return {-1, 0}
end
local new_bal = redis.call('INCRBY', bal_key, amount)
if idem_key and idem_key ~= '' then
    redis.call('SET', idem_key, new_bal, 'EX', ttl_sec)
end
return {0, new_bal}
`)

// keySeedScript sets a balance that does not exist. It forgets the holds taken
// from a balance that Redis lost: the new one does not have them deducted.
var keySeedScript = redis.NewScript(`
if redis.call('SETNX', KEYS[1], ARGV[1]) == 0 then
    return 0
end
redis.call('DEL', KEYS[2], KEYS[3])
return 1
`)

// keyGetBalanceSweepScript reclaims any expired holds before reading balance
// and returns {1, balance} when bal_key exists or {0, 0} when it is absent.
var keyGetBalanceSweepScript = redis.NewScript(`
local bal_key = KEYS[1]
local holds_key = KEYS[2]
local holdexp_key = KEYS[3]
local now_ms = tonumber(ARGV[1])
` + keyHoldSweepLua + `
local raw = redis.call('GET', bal_key)
if not raw then
    return {0, 0}
end
return {1, tonumber(raw) or 0}
`)

// keyReserveHoldScript sweeps expired holds, checks balance >= amount, deducts
// the hold, and records it with its expiry, so that a hold of a crashed replica
// comes back at the key's next call after its expiry. The list of holds itself
// never expires, as the balance does not: only a call on the key gives an
// expired hold back, and without the list its amount is lost.
var keyReserveHoldScript = redis.NewScript(`
local bal_key = KEYS[1]
local holds_key = KEYS[2]
local holdexp_key = KEYS[3]
local hold_id = ARGV[1]
local amount = tonumber(ARGV[2])
local expire_ms = tonumber(ARGV[3])
local now_ms = tonumber(ARGV[4])
if not amount or amount <= 0 then
    return -1
end
` + keyHoldSweepLua + `
-- Sent twice after a lost connection: the first one took the hold. Another
-- gateway's charge can have made the balance negative, which means "refused".
if redis.call('HEXISTS', holds_key, hold_id) == 1 then
    return math.max(tonumber(redis.call('GET', bal_key) or '0'), 0)
end
local balance = tonumber(redis.call('GET', bal_key) or '0')
if balance <= 0 or balance < amount then
    return -1
end
local new_bal = redis.call('DECRBY', bal_key, amount)
redis.call('HSET', holds_key, hold_id, amount)
redis.call('ZADD', holdexp_key, expire_ms, hold_id)
-- Gateways before this version gave both keys an expiry.
redis.call('PERSIST', holds_key)
redis.call('PERSIST', holdexp_key)
return new_bal
`)

// keyReleaseHoldScript idempotently releases an active hold, refunding its
// reserved microdollars back to bal_key if not already expired or settled.
var keyReleaseHoldScript = redis.NewScript(`
local bal_key = KEYS[1]
local holds_key = KEYS[2]
local holdexp_key = KEYS[3]
local hold_id = ARGV[1]
local now_ms = tonumber(ARGV[2])
` + keyHoldSweepLua + `
local held = tonumber(redis.call('HGET', holds_key, hold_id))
if not held then
    return tonumber(redis.call('GET', bal_key) or '0')
end
redis.call('HDEL', holds_key, hold_id)
redis.call('ZREM', holdexp_key, hold_id)
if held > 0 then
    return redis.call('INCRBY', bal_key, held)
end
return tonumber(redis.call('GET', bal_key) or '0')
`)

// keySettleHoldScript idempotently settles a hold against actual spend.
// If the hold already expired and was reclaimed, delta = actual (no double
// refund or lost charge). Repeated retries with the same hold_id are no-ops.
var keySettleHoldScript = redis.NewScript(`
local bal_key = KEYS[1]
local holds_key = KEYS[2]
local holdexp_key = KEYS[3]
local settled_key = KEYS[4]
local hold_id = ARGV[1]
local actual = tonumber(ARGV[2])
local now_ms = tonumber(ARGV[3])
local settled_ttl = tonumber(ARGV[4])
if not actual or actual < 0 then
    actual = 0
end
` + keyHoldSweepLua + `
if redis.call('HEXISTS', settled_key, hold_id) == 1 then
    return tonumber(redis.call('GET', bal_key) or '0')
end
local held = tonumber(redis.call('HGET', holds_key, hold_id) or '0')
redis.call('HDEL', holds_key, hold_id)
redis.call('ZREM', holdexp_key, hold_id)
redis.call('HSET', settled_key, hold_id, actual)
if settled_ttl > 0 then
    redis.call('EXPIRE', settled_key, settled_ttl)
end
local delta = actual - held
if delta > 0 then
    return redis.call('DECRBY', bal_key, delta)
elseif delta < 0 then
    return redis.call('INCRBY', bal_key, -delta)
end
return tonumber(redis.call('GET', bal_key) or '0')
`)

// LookupBalance atomically sweeps expired managed-key holds and reads the
// balance key, distinguishing a missing key from an explicit zero balance:
//   - present key (including explicit 0): (balance, true, nil)
//   - absent key: (0, false, nil)
//   - Redis unavailable or error: (-1, false, err)
func (s *CreditStore) LookupBalance(keyID string) (balance int64, exists bool, err error) {
	if s.client == nil || !s.client.Available() {
		return -1, false, ErrCreditStoreUnavailable
	}

	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()

	balKey, holdsKey, holdExpKey, _ := s.holdKeys(keyID)
	err = s.client.Do(func(rdb redis.UniversalClient) error {
		res, runErr := keyGetBalanceSweepScript.Run(ctx, rdb,
			[]string{balKey, holdsKey, holdExpKey},
			s.nowTime().UnixMilli(),
		).Int64Slice()
		if runErr != nil {
			return runErr
		}
		if len(res) != 2 {
			return fmt.Errorf("unexpected balance sweep reply length: %d", len(res))
		}
		exists = res[0] != 0
		balance = res[1]
		return nil
	})
	if err != nil {
		return -1, false, err
	}
	if !exists {
		return 0, false, nil
	}
	return balance, true, nil
}

// GetBalanceStrict returns the credit balance in microdollars after sweeping
// expired holds, or ErrBalanceAbsent when no key exists in Redis.
func (s *CreditStore) GetBalanceStrict(keyID string) (int64, error) {
	bal, exists, err := s.LookupBalance(keyID)
	if err != nil {
		return -1, err
	}
	if !exists {
		return -1, ErrBalanceAbsent
	}
	return bal, nil
}

// GetBalance returns the credit balance in microdollars, reclaiming any expired
// managed-key holds first. Returns (-1, false) if Redis is unavailable, and
// (0, true) for a missing key for backward compatibility; callers that must
// distinguish an absent key from an explicit zero balance should use
// LookupBalance or GetBalanceStrict.
func (s *CreditStore) GetBalance(keyID string) (int64, bool) {
	bal, exists, err := s.LookupBalance(keyID)
	if err != nil {
		return -1, false
	}
	if !exists {
		return 0, true
	}
	return bal, true
}

// DeductMicros atomically checks balance and deducts microdollars.
// Returns (newBalance, true) on success, or (-1, false) if unavailable.
// Returns the raw Redis result even if balance goes negative (caller decides).
func (s *CreditStore) DeductMicros(keyID string, amount int64) (int64, bool) {
	if s.client == nil || !s.client.Available() {
		return -1, false
	}

	var result int64
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()

	err := s.client.Do(func(rdb redis.UniversalClient) error {
		res, err := deductScript.Run(ctx, rdb,
			[]string{s.prefix + keyID},
			amount,
		).Int64()
		if err != nil {
			return err
		}
		result = res
		return nil
	})

	if err != nil {
		slog.Debug("redis credit deduct failed", "key", keyID, "error", err)
		return -1, false
	}
	return result, true
}

// keyReserveScript atomically verifies balance >= amount and deducts the hold.
// Returns the remaining balance (>= 0), or -1 if insufficient funds.
//
// KEYS[1] = credit key
// ARGV[1] = hold amount in microdollars
var keyReserveScript = redis.NewScript(`
local key = KEYS[1]
local amount = tonumber(ARGV[1])
local balance = tonumber(redis.call('GET', key) or "0")
if balance <= 0 or balance < amount then
    return -1
end
return redis.call('DECRBY', key, amount)
`)

// ReserveMicros atomically checks that balance >= amount (and > 0) and holds
// amount microdollars from keyID. Returns (newBalance, true) on success,
// (-1, true) when insufficient funds, or (-1, false) when Redis is unavailable.
func (s *CreditStore) ReserveMicros(keyID string, amount int64) (int64, bool) {
	if s.client == nil || !s.client.Available() {
		return -1, false
	}

	var result int64
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()

	err := s.client.Do(func(rdb redis.UniversalClient) error {
		res, err := keyReserveScript.Run(ctx, rdb,
			[]string{s.prefix + keyID},
			amount,
		).Int64()
		if err != nil {
			return err
		}
		result = res
		return nil
	})

	if err != nil {
		slog.Debug("redis credit reserve failed", "key", keyID, "error", err)
		return -1, false
	}
	return result, true
}

// ForceDeductMicros unconditionally deducts microdollars (DECRBY) without
// checking the current balance. Use this in post-response paths where the
// request already completed and spend must be recorded regardless of balance.
// Returns (newBalance, true) on success, or (-1, false) if Redis unavailable.
func (s *CreditStore) ForceDeductMicros(keyID string, amount int64) (int64, bool) {
	if s.client == nil || !s.client.Available() {
		return -1, false
	}

	var result int64
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()

	err := s.client.Do(func(rdb redis.UniversalClient) error {
		res, err := rdb.DecrBy(ctx, s.prefix+keyID, amount).Result()
		if err != nil {
			return err
		}
		result = res
		return nil
	})

	if err != nil {
		slog.Debug("redis credit force-deduct failed", "key", keyID, "error", err)
		return -1, false
	}
	return result, true
}

const topUpIdempotencyTTLSec = 86400 // 24h

// TopUpMicros atomically adds microdollars to an existing prepaid key balance
// in Redis. It returns ErrBalanceAbsent when Redis holds no balance for keyID
// (never creating one), and ErrCreditStoreUnavailable when Redis cannot be
// reached. When idempotencyKey is non-empty, repeated calls with the same key
// return the previously recorded balance without crediting again.
func (s *CreditStore) TopUpMicros(ctx context.Context, keyID string, amount int64, idempotencyKey string) (int64, error) {
	if amount <= 0 {
		return 0, fmt.Errorf("top-up amount must be positive")
	}
	if s == nil || s.client == nil || !s.client.Available() {
		return 0, ErrCreditStoreUnavailable
	}

	if ctx == nil {
		ctx = context.Background()
	}
	callCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()

	balKey := s.prefix + keyID
	keys := []string{balKey}
	if idempotencyKey != "" {
		keys = append(keys, balKey+":topup:"+idempotencyKey)
	}

	var status int64
	var newBal int64
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		res, err := keyTopUpScript.Run(callCtx, rdb, keys, amount, topUpIdempotencyTTLSec).Int64Slice()
		if err != nil {
			return err
		}
		if len(res) < 2 {
			return fmt.Errorf("unexpected top-up script result length %d", len(res))
		}
		status = res[0]
		newBal = res[1]
		return nil
	})
	if err != nil {
		slog.Debug("redis credit top-up failed", "key", keyID, "error", err)
		return 0, ErrCreditStoreUnavailable
	}
	switch status {
	case -1:
		return 0, ErrBalanceAbsent
	case -2:
		return 0, fmt.Errorf("top-up amount must be positive")
	default:
		return newBal, nil
	}
}

// AddMicros atomically adds microdollars and returns the new balance.
func (s *CreditStore) AddMicros(keyID string, amount int64) (int64, bool) {
	if s.client == nil || !s.client.Available() {
		return -1, false
	}

	var result int64
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()

	err := s.client.Do(func(rdb redis.UniversalClient) error {
		res, err := rdb.IncrBy(ctx, s.prefix+keyID, amount).Result()
		if err != nil {
			return err
		}
		result = res
		return nil
	})

	if err != nil {
		slog.Debug("redis credit add failed", "key", keyID, "error", err)
		return -1, false
	}
	return result, true
}

// SetBalance sets the credit balance for a key (used for seeding).
func (s *CreditStore) SetBalance(keyID string, micros int64) bool {
	if s.client == nil || !s.client.Available() {
		return false
	}

	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()

	err := s.client.Do(func(rdb redis.UniversalClient) error {
		return rdb.Set(ctx, s.prefix+keyID, micros, 0).Err()
	})
	return err == nil
}

// SeedBalance sets the credit balance only if the key does not already exist
// in Redis (SETNX). Used at startup to populate Redis from Postgres without
// overwriting balances that real traffic may have modified.
// Returns true if the value was set (key was new), false otherwise.
func (s *CreditStore) SeedBalance(keyID string, micros int64) bool {
	if s.client == nil || !s.client.Available() {
		return false
	}

	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()

	var seeded bool
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		balKey, holdsKey, holdExpKey, _ := s.holdKeys(keyID)
		n, err := keySeedScript.Run(ctx, rdb, []string{balKey, holdsKey, holdExpKey}, micros).Int()
		if err != nil {
			return err
		}
		seeded = n == 1
		return nil
	})

	if err != nil {
		slog.Debug("redis credit seed failed", "key", keyID, "error", err)
		return false
	}
	return seeded
}

// ReserveKeyHold atomically sweeps expired holds, verifies balance >= amount,
// and reserves amount microdollars under holdID with a bounded TTL.
func (s *CreditStore) ReserveKeyHold(keyID, holdID string, amount int64, ttl time.Duration) (int64, bool) {
	if s.client == nil || !s.client.Available() || holdID == "" || amount <= 0 {
		return -1, false
	}
	if ttl <= 0 {
		ttl = 5 * time.Minute
	}
	now := s.nowTime()
	expireMs := now.Add(ttl).UnixMilli()

	var result int64
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()

	balKey, holdsKey, holdExpKey, _ := s.holdKeys(keyID)
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		res, err := keyReserveHoldScript.Run(ctx, rdb,
			[]string{balKey, holdsKey, holdExpKey},
			holdID, amount, expireMs, now.UnixMilli(),
		).Int64()
		if err != nil {
			return err
		}
		result = res
		return nil
	})
	if err != nil {
		slog.Debug("redis credit reserve-hold failed", "key", keyID, "error", err)
		return -1, false
	}
	return result, true
}

// ReleaseKeyHold idempotently releases an active TTL hold and refunds its
// reserved microdollars if it has not already expired or been settled.
func (s *CreditStore) ReleaseKeyHold(keyID, holdID string) (int64, bool) {
	if s.client == nil || !s.client.Available() || holdID == "" {
		return -1, false
	}
	var result int64
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()

	balKey, holdsKey, holdExpKey, _ := s.holdKeys(keyID)
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		res, err := keyReleaseHoldScript.Run(ctx, rdb,
			[]string{balKey, holdsKey, holdExpKey},
			holdID, s.nowTime().UnixMilli(),
		).Int64()
		if err != nil {
			return err
		}
		result = res
		return nil
	})
	if err != nil {
		slog.Debug("redis credit release-hold failed", "key", keyID, "error", err)
		return -1, false
	}
	return result, true
}

// SettleKeyHold idempotently settles a TTL hold against actualMicros.
func (s *CreditStore) SettleKeyHold(keyID, holdID string, actualMicros int64) (int64, bool) {
	if s.client == nil || !s.client.Available() || holdID == "" {
		return -1, false
	}
	if actualMicros < 0 {
		actualMicros = 0
	}
	var result int64
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()

	balKey, holdsKey, holdExpKey, settledKey := s.holdKeys(keyID)
	err := s.client.Do(func(rdb redis.UniversalClient) error {
		res, err := keySettleHoldScript.Run(ctx, rdb,
			[]string{balKey, holdsKey, holdExpKey, settledKey},
			holdID, actualMicros, s.nowTime().UnixMilli(), int64(3600),
		).Int64()
		if err != nil {
			return err
		}
		result = res
		return nil
	})
	if err != nil {
		slog.Debug("redis credit settle-hold failed", "key", keyID, "error", err)
		return -1, false
	}
	return result, true
}

// HasBalance reports whether a balance is stored for keyID at all. Callers
// that need both the balance and existence in one atomic round-trip should use
// LookupBalance. ok is false when Redis could not be asked.
func (s *CreditStore) HasBalance(keyID string) (exists, ok bool) {
	if s.client == nil || !s.client.Available() {
		return false, false
	}

	var n int64
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()

	err := s.client.Do(func(rdb redis.UniversalClient) error {
		var err error
		n, err = rdb.Exists(ctx, s.prefix+keyID).Result()
		return err
	})
	if err != nil {
		return false, false
	}
	return n > 0, true
}

// Available returns true if Redis is reachable.
func (s *CreditStore) Available() bool {
	return s.client != nil && s.client.Available()
}
