package accountpool

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strings"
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
	rdb    redis.UniversalClient
	prefix string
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

func (s *RedisStore) accountsHashKey() string          { return s.prefix + "accounts" }
func (s *RedisStore) policiesHashKey() string          { return s.prefix + "policies" }
func (s *RedisStore) oauthConfigHashKey(ws string) string { return s.prefix + "oauth_cfg:" + ws }
func (s *RedisStore) pendingKey(state string) string   { return s.prefix + "pending:" + state }
func (s *RedisStore) pendingIndexKey() string          { return s.prefix + "pending_idx" }

func (s *RedisStore) ctx() (context.Context, context.CancelFunc) {
	return context.WithTimeout(context.Background(), redisOpTimeout)
}

// Count returns the number of stored accounts for workspaceID (or global when empty).
func (s *RedisStore) Count(workspaceID string) int {
	return len(s.List(workspaceID))
}

// List returns all accounts belonging to workspaceID (or all accounts when workspaceID == "").
func (s *RedisStore) List(workspaceID string) []*Account {
	ctx, cancel := s.ctx()
	defer cancel()
	vals, err := s.rdb.HGetAll(ctx, s.accountsHashKey()).Result()
	if err != nil {
		return nil
	}
	out := make([]*Account, 0, len(vals))
	for _, raw := range vals {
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
	ctx, cancel := s.ctx()
	defer cancel()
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

// Put inserts or replaces an account in Redis.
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
	if err := s.rdb.HSet(ctx, s.accountsHashKey(), acct.ID, raw).Err(); err != nil {
		return fmt.Errorf("storing account in redis: %w", err)
	}
	return nil
}

// Update reads, mutates, and persists an account using optimistic WATCH/MULTI/EXEC retry.
func (s *RedisStore) Update(id string, fn func(*Account) error) (*Account, error) {
	if id == "" || fn == nil {
		return nil, ErrInvalidInput
	}
	ctx, cancel := s.ctx()
	defer cancel()
	hashKey := s.accountsHashKey()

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
	ctx, cancel := s.ctx()
	defer cancel()
	n, err := s.rdb.HDel(ctx, s.accountsHashKey(), id).Result()
	if err != nil {
		return false, fmt.Errorf("deleting account from redis: %w", err)
	}
	return n > 0, nil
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
