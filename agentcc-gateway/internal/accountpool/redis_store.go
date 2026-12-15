package accountpool

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"github.com/redis/go-redis/v9"
)

const redisOpTimeout = 5 * time.Second

// consumePendingLua atomically verifies ownership of a pending OAuth state key
// before deleting it single-use so start-on-Pod-A / exchange-on-Pod-B succeeds
// across replicas while cross-user hijack attempts fail closed without deleting
// the legitimate owner's state.
//
// KEYS[1]: pending key
// KEYS[2]: pending index zset (state -> expiry unix ms)
// ARGV[1]: expected workspace_id
// ARGV[2]: expected owner_user_id
// ARGV[3]: state
var consumePendingLua = redis.NewScript(`
local raw = redis.call('GET', KEYS[1])
if not raw then
  redis.call('ZREM', KEYS[2], ARGV[3])
  return {'missing', ''}
end
local obj = cjson.decode(raw)
if obj['workspace_id'] ~= ARGV[1] then
  return {'forbidden', ''}
end
if obj['owner_user_id'] ~= nil and obj['owner_user_id'] ~= '' and obj['owner_user_id'] ~= ARGV[2] then
  return {'forbidden', ''}
end
redis.call('DEL', KEYS[1])
redis.call('ZREM', KEYS[2], ARGV[3])
return {'ok', raw}
`)

// RedisStore persists Connected Accounts, workspace pool policies, encrypted
// OAuth client app configs, and TTL-scoped single-use pending OAuth states in
// Redis so state survives restarts and is shared across all gateway replicas.
type RedisStore struct {
	rdb            redis.UniversalClient
	prefix         string
	legacyMigrated atomic.Bool
}

var (
	_ Store             = (*RedisStore)(nil)
	_ PolicyStore       = (*RedisStore)(nil)
	_ OAuthConfigStore  = (*RedisStore)(nil)
	_ PendingOAuthStore = (*RedisStore)(nil)
)

// NewRedisStore creates a Redis-backed durable account pool store under prefix.
func NewRedisStore(rdb redis.UniversalClient, prefix string) (*RedisStore, error) {
	if rdb == nil {
		return nil, fmt.Errorf("%w: redis client is nil", ErrDurableStoreRequired)
	}
	if strings.TrimSpace(prefix) == "" {
		prefix = "agentcc:accountpool:"
	}
	return &RedisStore{
		rdb:    rdb,
		prefix: prefix,
	}, nil
}

// IsDurable reports that RedisStore persists outside pod memory.
func (s *RedisStore) IsDurable() bool {
	return s != nil && s.rdb != nil
}

func (s *RedisStore) accountsHashKey() string             { return s.prefix + "accounts" }
func (s *RedisStore) wsAccountsHashKey(ws string) string  { return s.prefix + "accounts:ws:" + ws }
func (s *RedisStore) accountsIndexHashKey() string        { return s.prefix + "accounts_idx" }
func (s *RedisStore) unverifiedSetKey() string            { return s.prefix + "accounts_unverified" }
func (s *RedisStore) policiesHashKey() string             { return s.prefix + "policies" }
func (s *RedisStore) oauthConfigHashKey(ws string) string { return s.prefix + "oauth_cfg:" + ws }
func (s *RedisStore) pendingKey(state string) string      { return s.prefix + "pending:" + state }
func (s *RedisStore) pendingIndexKey() string             { return s.prefix + "pending_idx" }

func (s *RedisStore) ctx() (context.Context, context.CancelFunc) {
	return context.WithTimeout(context.Background(), redisOpTimeout)
}

// migrateLegacyAccountsOnce lazily moves any pre-existing accounts stored in
// the legacy global hash (<prefix>accounts) into per-workspace hashes
// (<prefix>accounts:ws:<workspace_id>) and the account-id index so existing
// deployments upgrade seamlessly while eliminating cross-tenant HGETALL reads.
func (s *RedisStore) migrateLegacyAccountsOnce() {
	if s.legacyMigrated.Load() {
		return
	}
	ctx, cancel := s.ctx()
	defer cancel()
	n, err := s.rdb.HLen(ctx, s.accountsHashKey()).Result()
	if err != nil {
		return
	}
	if n == 0 {
		s.legacyMigrated.Store(true)
		return
	}
	vals, err := s.rdb.HGetAll(ctx, s.accountsHashKey()).Result()
	if err != nil {
		return
	}
	_, err = s.rdb.TxPipelined(ctx, func(p redis.Pipeliner) error {
		for id, raw := range vals {
			var a Account
			if uErr := json.Unmarshal([]byte(raw), &a); uErr != nil || a.ID == "" {
				continue
			}
			p.HSet(ctx, s.wsAccountsHashKey(a.WorkspaceID), a.ID, raw)
			p.HSet(ctx, s.accountsIndexHashKey(), a.ID, a.WorkspaceID)
			if a.ModelsVerified {
				p.SRem(ctx, s.unverifiedSetKey(), a.ID)
			} else {
				p.SAdd(ctx, s.unverifiedSetKey(), a.ID)
			}
			p.HDel(ctx, s.accountsHashKey(), id)
		}
		return nil
	})
	if err == nil {
		s.legacyMigrated.Store(true)
	}
}

// Count returns the number of stored accounts for workspaceID (or global when empty) in O(1).
func (s *RedisStore) Count(workspaceID string) int {
	s.migrateLegacyAccountsOnce()
	ctx, cancel := s.ctx()
	defer cancel()
	if workspaceID != "" {
		n, err := s.rdb.HLen(ctx, s.wsAccountsHashKey(workspaceID)).Result()
		if err != nil {
			return 0
		}
		return int(n)
	}
	n, err := s.rdb.HLen(ctx, s.accountsIndexHashKey()).Result()
	if err != nil {
		return 0
	}
	return int(n)
}

// CountUnverified returns the number of unverified accounts for workspaceID (or global when empty).
func (s *RedisStore) CountUnverified(workspaceID string) int {
	s.migrateLegacyAccountsOnce()
	if workspaceID != "" {
		accts := s.List(workspaceID)
		n := 0
		for _, a := range accts {
			if a != nil && !a.ModelsVerified {
				n++
			}
		}
		return n
	}
	ctx, cancel := s.ctx()
	defer cancel()
	n, err := s.rdb.SCard(ctx, s.unverifiedSetKey()).Result()
	if err != nil {
		return 0
	}
	return int(n)
}

// List returns all accounts belonging to workspaceID (or all accounts when workspaceID == "").
// Per-workspace calls read ONLY that workspace's Redis hash (zero cross-tenant reads).
func (s *RedisStore) List(workspaceID string) []*Account {
	s.migrateLegacyAccountsOnce()
	ctx, cancel := s.ctx()
	defer cancel()

	var rawEntries []string
	if workspaceID != "" {
		vals, err := s.rdb.HGetAll(ctx, s.wsAccountsHashKey(workspaceID)).Result()
		if err != nil || len(vals) == 0 {
			return nil
		}
		rawEntries = make([]string, 0, len(vals))
		for _, raw := range vals {
			rawEntries = append(rawEntries, raw)
		}
	} else {
		idx, err := s.rdb.HGetAll(ctx, s.accountsIndexHashKey()).Result()
		if err != nil || len(idx) == 0 {
			return nil
		}
		workspaces := make(map[string]struct{})
		for _, ws := range idx {
			workspaces[ws] = struct{}{}
		}
		for ws := range workspaces {
			vals, err := s.rdb.HGetAll(ctx, s.wsAccountsHashKey(ws)).Result()
			if err != nil {
				continue
			}
			for _, raw := range vals {
				rawEntries = append(rawEntries, raw)
			}
		}
	}

	out := make([]*Account, 0, len(rawEntries))
	for _, raw := range rawEntries {
		var a Account
		if err := json.Unmarshal([]byte(raw), &a); err != nil || a.ID == "" {
			continue
		}
		if workspaceID != "" && a.WorkspaceID != workspaceID {
			continue
		}
		out = append(out, cloneAccount(&a))
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].CreatedAt.Equal(out[j].CreatedAt) {
			return out[i].ID < out[j].ID
		}
		return out[i].CreatedAt.Before(out[j].CreatedAt)
	})
	return out
}

// Get returns the account with id from Redis.
func (s *RedisStore) Get(id string) (*Account, bool) {
	if id == "" {
		return nil, false
	}
	s.migrateLegacyAccountsOnce()
	ctx, cancel := s.ctx()
	defer cancel()
	ws, err := s.rdb.HGet(ctx, s.accountsIndexHashKey(), id).Result()
	if err == nil {
		raw, gErr := s.rdb.HGet(ctx, s.wsAccountsHashKey(ws), id).Result()
		if gErr == nil {
			var a Account
			if uErr := json.Unmarshal([]byte(raw), &a); uErr == nil && a.ID != "" {
				return cloneAccount(&a), true
			}
		}
	}
	// Fallback to legacy hash if not yet migrated.
	raw, err := s.rdb.HGet(ctx, s.accountsHashKey(), id).Result()
	if err != nil {
		return nil, false
	}
	var a Account
	if err := json.Unmarshal([]byte(raw), &a); err != nil || a.ID == "" {
		return nil, false
	}
	return cloneAccount(&a), true
}

// Put inserts or replaces an account in its per-workspace Redis hash.
func (s *RedisStore) Put(acct *Account) error {
	if acct == nil || acct.ID == "" {
		return ErrInvalidInput
	}
	raw, err := json.Marshal(acct)
	if err != nil {
		return fmt.Errorf("encoding account: %w", err)
	}
	ctx, cancel := s.ctx()
	defer cancel()
	_, err = s.rdb.TxPipelined(ctx, func(p redis.Pipeliner) error {
		p.HSet(ctx, s.wsAccountsHashKey(acct.WorkspaceID), acct.ID, raw)
		p.HSet(ctx, s.accountsIndexHashKey(), acct.ID, acct.WorkspaceID)
		if acct.ModelsVerified {
			p.SRem(ctx, s.unverifiedSetKey(), acct.ID)
		} else {
			p.SAdd(ctx, s.unverifiedSetKey(), acct.ID)
		}
		p.HDel(ctx, s.accountsHashKey(), acct.ID)
		return nil
	})
	if err != nil {
		return fmt.Errorf("storing account in redis: %w", err)
	}
	return nil
}

// Update reads, mutates, and persists an account using optimistic WATCH/MULTI/EXEC retry
// scoped strictly to the account's per-workspace Redis hash.
func (s *RedisStore) Update(id string, fn func(*Account) error) (*Account, error) {
	if id == "" || fn == nil {
		return nil, ErrInvalidInput
	}
	s.migrateLegacyAccountsOnce()
	ctx, cancel := s.ctx()
	defer cancel()

	ws, err := s.rdb.HGet(ctx, s.accountsIndexHashKey(), id).Result()
	if errors.Is(err, redis.Nil) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	hashKey := s.wsAccountsHashKey(ws)

	for attempt := 0; attempt < 5; attempt++ {
		var updated *Account
		err := s.rdb.Watch(ctx, func(tx *redis.Tx) error {
			raw, err := tx.HGet(ctx, hashKey, id).Result()
			if errors.Is(err, redis.Nil) {
				return ErrNotFound
			}
			if err != nil {
				return err
			}
			var cur Account
			if err := json.Unmarshal([]byte(raw), &cur); err != nil || cur.ID == "" {
				return ErrNotFound
			}
			cp := cloneAccount(&cur)
			if err := fn(cp); err != nil {
				return err
			}
			encoded, err := json.Marshal(cp)
			if err != nil {
				return err
			}
			_, err = tx.TxPipelined(ctx, func(p redis.Pipeliner) error {
				p.HSet(ctx, hashKey, id, encoded)
				if cp.ModelsVerified {
					p.SRem(ctx, s.unverifiedSetKey(), id)
				} else {
					p.SAdd(ctx, s.unverifiedSetKey(), id)
				}
				return nil
			})
			if err != nil {
				return err
			}
			updated = cp
			return nil
		}, hashKey)
		if errors.Is(err, redis.TxFailedErr) {
			continue
		}
		if err != nil {
			return nil, err
		}
		return cloneAccount(updated), nil
	}
	return nil, fmt.Errorf("concurrent update conflict for account %s", id)
}

// Delete removes an account from Redis.
func (s *RedisStore) Delete(id string) bool {
	deleted, err := s.DeleteDurable(id)
	return deleted && err == nil
}

// DeleteDurable removes an account from Redis and returns any persistence error.
func (s *RedisStore) DeleteDurable(id string) (bool, error) {
	if id == "" {
		return false, nil
	}
	s.migrateLegacyAccountsOnce()
	ctx, cancel := s.ctx()
	defer cancel()
	ws, idxErr := s.rdb.HGet(ctx, s.accountsIndexHashKey(), id).Result()
	var wsDelCmd *redis.IntCmd
	var legacyDelCmd *redis.IntCmd
	_, err := s.rdb.TxPipelined(ctx, func(p redis.Pipeliner) error {
		if idxErr == nil {
			wsDelCmd = p.HDel(ctx, s.wsAccountsHashKey(ws), id)
		}
		p.HDel(ctx, s.accountsIndexHashKey(), id)
		p.SRem(ctx, s.unverifiedSetKey(), id)
		legacyDelCmd = p.HDel(ctx, s.accountsHashKey(), id)
		return nil
	})
	if err != nil {
		return false, fmt.Errorf("deleting account from redis: %w", err)
	}
	var deleted int64
	if wsDelCmd != nil {
		deleted += wsDelCmd.Val()
	}
	if legacyDelCmd != nil {
		deleted += legacyDelCmd.Val()
	}
	return deleted > 0, nil
}

// GetPolicy loads a workspace PoolPolicy from Redis.
func (s *RedisStore) GetPolicy(workspaceID string) (PoolPolicy, bool) {
	if workspaceID == "" {
		return PoolPolicy{}, false
	}
	ctx, cancel := s.ctx()
	defer cancel()
	raw, err := s.rdb.HGet(ctx, s.policiesHashKey(), workspaceID).Result()
	if err != nil {
		return PoolPolicy{}, false
	}
	var pol PoolPolicy
	if err := json.Unmarshal([]byte(raw), &pol); err != nil {
		return PoolPolicy{}, false
	}
	return pol, true
}

// PutPolicy persists a workspace PoolPolicy in Redis.
func (s *RedisStore) PutPolicy(workspaceID string, policy PoolPolicy) error {
	if workspaceID == "" {
		return ErrInvalidInput
	}
	raw, err := json.Marshal(policy)
	if err != nil {
		return fmt.Errorf("encoding policy: %w", err)
	}
	ctx, cancel := s.ctx()
	defer cancel()
	if err := s.rdb.HSet(ctx, s.policiesHashKey(), workspaceID, raw).Err(); err != nil {
		return fmt.Errorf("storing policy in redis: %w", err)
	}
	return nil
}

// ListPolicies returns all persisted workspace policies from Redis.
func (s *RedisStore) ListPolicies() map[string]PoolPolicy {
	ctx, cancel := s.ctx()
	defer cancel()
	vals, err := s.rdb.HGetAll(ctx, s.policiesHashKey()).Result()
	if err != nil {
		return nil
	}
	out := make(map[string]PoolPolicy, len(vals))
	for ws, raw := range vals {
		var pol PoolPolicy
		if err := json.Unmarshal([]byte(raw), &pol); err == nil && ws != "" {
			out[ws] = pol
		}
	}
	return out
}

// GetOAuthClientConfig loads a workspace OAuth client config from Redis.
func (s *RedisStore) GetOAuthClientConfig(workspaceID, provider string) (StoredOAuthClientConfig, bool) {
	if workspaceID == "" || provider == "" {
		return StoredOAuthClientConfig{}, false
	}
	ctx, cancel := s.ctx()
	defer cancel()
	raw, err := s.rdb.HGet(ctx, s.oauthConfigHashKey(workspaceID), provider).Result()
	if err != nil {
		return StoredOAuthClientConfig{}, false
	}
	var cfg StoredOAuthClientConfig
	if err := json.Unmarshal([]byte(raw), &cfg); err != nil {
		return StoredOAuthClientConfig{}, false
	}
	return cloneOAuthClientConfig(cfg), true
}

// PutOAuthClientConfig persists a workspace OAuth client config in Redis.
func (s *RedisStore) PutOAuthClientConfig(workspaceID string, cfg StoredOAuthClientConfig) error {
	if workspaceID == "" || cfg.Provider == "" {
		return ErrInvalidInput
	}
	raw, err := json.Marshal(cfg)
	if err != nil {
		return fmt.Errorf("encoding oauth client config: %w", err)
	}
	ctx, cancel := s.ctx()
	defer cancel()
	if err := s.rdb.HSet(ctx, s.oauthConfigHashKey(workspaceID), cfg.Provider, raw).Err(); err != nil {
		return fmt.Errorf("storing oauth client config in redis: %w", err)
	}
	return nil
}

// ListOAuthClientConfigs returns all persisted workspace OAuth client configs from Redis.
func (s *RedisStore) ListOAuthClientConfigs(workspaceID string) []StoredOAuthClientConfig {
	if workspaceID == "" {
		return nil
	}
	ctx, cancel := s.ctx()
	defer cancel()
	vals, err := s.rdb.HGetAll(ctx, s.oauthConfigHashKey(workspaceID)).Result()
	if err != nil {
		return nil
	}
	out := make([]StoredOAuthClientConfig, 0, len(vals))
	for _, raw := range vals {
		var cfg StoredOAuthClientConfig
		if err := json.Unmarshal([]byte(raw), &cfg); err == nil && cfg.Provider != "" {
			out = append(out, cloneOAuthClientConfig(cfg))
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Provider < out[j].Provider })
	return out
}

// PutPending stores an encrypted pending OAuth PKCE state in Redis with TTL.
func (s *RedisStore) PutPending(entry StoredPendingOAuth) error {
	if entry.State == "" {
		return ErrInvalidInput
	}
	ttl := time.Until(entry.ExpiresAt)
	if ttl <= 0 {
		ttl = defaultStateTTL
	}
	raw, err := json.Marshal(entry)
	if err != nil {
		return fmt.Errorf("encoding pending oauth state: %w", err)
	}
	ctx, cancel := s.ctx()
	defer cancel()
	_, err = s.rdb.TxPipelined(ctx, func(p redis.Pipeliner) error {
		p.Set(ctx, s.pendingKey(entry.State), raw, ttl)
		p.ZAdd(ctx, s.pendingIndexKey(), redis.Z{
			Score:  float64(entry.ExpiresAt.UnixMilli()),
			Member: entry.State,
		})
		return nil
	})
	if err != nil {
		return fmt.Errorf("storing pending oauth state in redis: %w", err)
	}
	return nil
}

// ConsumePendingOwned atomically verifies workspace & owner ownership, deletes
// the pending OAuth state in Redis, and returns it for single-use PKCE exchange.
func (s *RedisStore) ConsumePendingOwned(state, workspaceID, ownerUserID string, now time.Time) (StoredPendingOAuth, bool, error) {
	if state == "" {
		return StoredPendingOAuth{}, false, nil
	}
	ctx, cancel := s.ctx()
	defer cancel()
	res, err := consumePendingLua.Run(
		ctx,
		s.rdb,
		[]string{s.pendingKey(state), s.pendingIndexKey()},
		workspaceID,
		ownerUserID,
		state,
	).StringSlice()
	if err != nil {
		return StoredPendingOAuth{}, false, fmt.Errorf("consuming pending oauth state in redis: %w", err)
	}
	if len(res) < 2 {
		return StoredPendingOAuth{}, false, nil
	}
	switch res[0] {
	case "missing":
		return StoredPendingOAuth{}, false, nil
	case "forbidden":
		return StoredPendingOAuth{}, false, ErrForbidden
	case "ok":
		var entry StoredPendingOAuth
		if err := json.Unmarshal([]byte(res[1]), &entry); err != nil {
			return StoredPendingOAuth{}, false, ErrInvalidOAuthState
		}
		if now.After(entry.ExpiresAt) {
			return StoredPendingOAuth{}, false, nil
		}
		return entry, true, nil
	default:
		return StoredPendingOAuth{}, false, nil
	}
}

// CountPending counts active non-expired pending OAuth states across replicas.
func (s *RedisStore) CountPending(workspaceID, ownerUserID string, now time.Time) (global, ws, user int) {
	ctx, cancel := s.ctx()
	defer cancel()
	nowMs := fmt.Sprintf("%d", now.UnixMilli())
	_ = s.rdb.ZRemRangeByScore(ctx, s.pendingIndexKey(), "-inf", nowMs).Err()
	states, err := s.rdb.ZRange(ctx, s.pendingIndexKey(), 0, -1).Result()
	if err != nil || len(states) == 0 {
		return 0, 0, 0
	}
	keys := make([]string, len(states))
	for i, st := range states {
		keys[i] = s.pendingKey(st)
	}
	vals, err := s.rdb.MGet(ctx, keys...).Result()
	if err != nil {
		return 0, 0, 0
	}
	for _, rawVal := range vals {
		rawStr, ok := rawVal.(string)
		if !ok || rawStr == "" {
			continue
		}
		var entry StoredPendingOAuth
		if err := json.Unmarshal([]byte(rawStr), &entry); err != nil || now.After(entry.ExpiresAt) {
			continue
		}
		global++
		if entry.WorkspaceID == workspaceID {
			ws++
			if ownerUserID != "" && entry.OwnerUserID == ownerUserID {
				user++
			}
		}
	}
	return global, ws, user
}

// SweepExpiredPending cleans expired entries from the pending index zset.
func (s *RedisStore) SweepExpiredPending(now time.Time) int {
	ctx, cancel := s.ctx()
	defer cancel()
	n, err := s.rdb.ZRemRangeByScore(ctx, s.pendingIndexKey(), "-inf", fmt.Sprintf("%d", now.UnixMilli())).Result()
	if err != nil {
		return 0
	}
	return int(n)
}

func (s *RedisStore) quotaDayKey(accountID, dayKey string) string {
	return s.prefix + "quota:day:" + accountID + ":" + dayKey
}

func (s *RedisStore) quotaMonthKey(accountID, monthKey string) string {
	return s.prefix + "quota:month:" + accountID + ":" + monthKey
}

// IncrementQuotaUsage atomically increments daily token and monthly USD usage in Redis
// so caps are enforced consistently across all gateway replicas and restarts.
func (s *RedisStore) IncrementQuotaUsage(accountID, dayKey, monthKey string, tokens int64, usd float64) (int64, float64, bool) {
	if accountID == "" {
		return 0, 0, false
	}
	ctx, cancel := s.ctx()
	defer cancel()

	var daily int64
	if dayKey != "" {
		k := s.quotaDayKey(accountID, dayKey)
		var err error
		if tokens > 0 {
			daily, err = s.rdb.IncrBy(ctx, k, tokens).Result()
			if err == nil {
				_ = s.rdb.Expire(ctx, k, 48*time.Hour).Err()
			}
		} else {
			daily, err = s.rdb.Get(ctx, k).Int64()
			if errors.Is(err, redis.Nil) {
				err = nil
			}
		}
		if err != nil {
			return 0, 0, false
		}
	}

	var monthly float64
	if monthKey != "" {
		k := s.quotaMonthKey(accountID, monthKey)
		var err error
		if usd > 0 {
			monthly, err = s.rdb.IncrByFloat(ctx, k, usd).Result()
			if err == nil {
				_ = s.rdb.Expire(ctx, k, 35*24*time.Hour).Err()
			}
		} else {
			monthly, err = s.rdb.Get(ctx, k).Float64()
			if errors.Is(err, redis.Nil) {
				err = nil
			}
		}
		if err != nil {
			return 0, 0, false
		}
	}
	return daily, monthly, true
}

// GetQuotaUsage reads the shared daily token and monthly USD usage counters from Redis.
func (s *RedisStore) GetQuotaUsage(accountID, dayKey, monthKey string) (int64, float64, bool) {
	if accountID == "" {
		return 0, 0, false
	}
	ctx, cancel := s.ctx()
	defer cancel()

	var daily int64
	if dayKey != "" {
		v, err := s.rdb.Get(ctx, s.quotaDayKey(accountID, dayKey)).Int64()
		if err != nil && !errors.Is(err, redis.Nil) {
			return 0, 0, false
		}
		daily = v
	}
	var monthly float64
	if monthKey != "" {
		v, err := s.rdb.Get(ctx, s.quotaMonthKey(accountID, monthKey)).Float64()
		if err != nil && !errors.Is(err, redis.Nil) {
			return 0, 0, false
		}
		monthly = v
	}
	return daily, monthly, true
}

// DeleteQuotaUsage cleans up current-window quota keys for a deleted account.
func (s *RedisStore) DeleteQuotaUsage(accountID string) {
	if accountID == "" {
		return
	}
	ctx, cancel := s.ctx()
	defer cancel()
	now := time.Now().UTC()
	_ = s.rdb.Del(ctx,
		s.quotaDayKey(accountID, now.Format("2006-01-02")),
		s.quotaMonthKey(accountID, now.Format("2006-01")),
		s.quotaReservationKey(accountID),
	).Err()
}

func (s *RedisStore) quotaReservationKey(accountID string) string {
	return s.prefix + "quota:resv:" + accountID
}

// reserveQuotaScript checks used + outstanding reservations against each cap and, while there is
// headroom, records the reservation, all in one atomic step (OME-1512). Expired reservations are
// dropped as the hash is read. KEYS: day usage, month usage, reservation hash. ARGV: id, tokens,
// usd, token cap, usd cap, now (ms), ttl (ms).
var reserveQuotaScript = redis.NewScript(`
local used_t = tonumber(redis.call('GET', KEYS[1]) or '0') or 0
local used_u = tonumber(redis.call('GET', KEYS[2]) or '0') or 0
local now = tonumber(ARGV[6])
local ttl = tonumber(ARGV[7])
local res_t, res_u = 0, 0
local all = redis.call('HGETALL', KEYS[3])
for i = 1, #all, 2 do
  local t, u, exp = string.match(all[i + 1], '^(%S+) (%S+) (%S+)$')
  if (not exp) or tonumber(exp) <= now then
    redis.call('HDEL', KEYS[3], all[i])
  else
    res_t = res_t + (tonumber(t) or 0)
    res_u = res_u + (tonumber(u) or 0)
  end
end
local tcap = tonumber(ARGV[4])
local ucap = tonumber(ARGV[5])
if tcap > 0 and used_t + res_t >= tcap then return 0 end
if ucap > 0 and used_u + res_u >= ucap then return 0 end
redis.call('HSET', KEYS[3], ARGV[1], ARGV[2] .. ' ' .. ARGV[3] .. ' ' .. tostring(now + ttl))
redis.call('PEXPIRE', KEYS[3], ttl * 2)
return 1
`)

// ReserveQuota atomically reserves cap headroom for one request across every replica sharing this
// Redis. handled is false when Redis could not be reached (the tracker then reserves locally).
func (s *RedisStore) ReserveQuota(accountID, dayKey, monthKey, reservationID string, tokens int64, usd float64, tokenCap int64, usdCap float64, now time.Time, ttl time.Duration) (bool, bool) {
	if accountID == "" || reservationID == "" {
		return false, false
	}
	if ttl <= 0 {
		ttl = DefaultQuotaReservationTTL
	}
	ctx, cancel := s.ctx()
	defer cancel()
	res, err := reserveQuotaScript.Run(ctx, s.rdb,
		[]string{s.quotaDayKey(accountID, dayKey), s.quotaMonthKey(accountID, monthKey), s.quotaReservationKey(accountID)},
		reservationID,
		strconv.FormatInt(tokens, 10),
		strconv.FormatFloat(usd, 'f', -1, 64),
		strconv.FormatInt(tokenCap, 10),
		strconv.FormatFloat(usdCap, 'f', -1, 64),
		strconv.FormatInt(now.UnixMilli(), 10),
		strconv.FormatInt(ttl.Milliseconds(), 10),
	).Int64()
	if err != nil {
		return false, false
	}
	return res == 1, true
}

// ReleaseQuota removes a reservation (after its usage was recorded, or when the request failed).
func (s *RedisStore) ReleaseQuota(accountID, reservationID string) {
	if accountID == "" || reservationID == "" {
		return
	}
	ctx, cancel := s.ctx()
	defer cancel()
	_ = s.rdb.HDel(ctx, s.quotaReservationKey(accountID), reservationID).Err()
}
