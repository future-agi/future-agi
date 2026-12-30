package accountpool

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/redis/go-redis/v9"
)

const (
	redisOpTimeout       = 5 * time.Second
	defaultRedisCacheTTL = 15 * time.Second
	// redisIndexBackfillTimeout bounds the one-time walk that rebuilds the
	// per-workspace indexes for accounts written before those indexes existed.
	redisIndexBackfillTimeout = 60 * time.Second
	// redisIndexBackfillRetries bounds WATCH retries for one workspace hash.
	redisIndexBackfillRetries = 10
)

// AccountLimits describes per-workspace, per-user, and optional global caps
// enforced atomically when storing a connected account.
type AccountLimits struct {
	MaxPerWorkspace           int
	MaxGlobal                 int
	MaxUnverifiedPerWorkspace int
	MaxUnverifiedPerUser      int
	MaxUnverifiedGlobal       int
}

// AtomicLimitStore enforces connected account quotas atomically on write and
// fails closed on backend errors.
type AtomicLimitStore interface {
	PutWithLimits(acct *Account, limits AccountLimits) error
}

// WorkspaceAccountChecker reports whether a workspace has at least one stored
// account without pulling other tenants' data.
type WorkspaceAccountChecker interface {
	HasWorkspaceAccounts(workspaceID string) (bool, error)
}

// StrictCounterStore returns account counts and surfaces backend errors so
// callers fail closed rather than allowing writes when the store is degraded.
type StrictCounterStore interface {
	CountErr(workspaceID string) (int, error)
	CountUnverifiedErr(workspaceID string) (int, error)
	CountUnverifiedByUserErr(workspaceID, ownerUserID string) (int, error)
}

// RefreshCoordinator elects a single leader replica for periodic model refresh
// ticks and enumerates active workspaces for per-workspace refresh iteration.
type RefreshCoordinator interface {
	TryAcquireRefreshLeader(ctx context.Context, ownerID string, ttl time.Duration) (bool, error)
	ListWorkspaces(ctx context.Context) ([]string, error)
}

// updatePendingIfExistsLua updates an existing pending OAuth state in place
// while preserving its TTL, refusing to resurrect deleted or consumed keys.
//
// KEYS[1]: pending key
// ARGV[1]: serialized JSON StoredPendingOAuth
var updatePendingIfExistsLua = redis.NewScript(`
if redis.call("EXISTS", KEYS[1]) == 0 then
  return 0
end
redis.call("SET", KEYS[1], ARGV[1], "KEEPTTL")
return 1
`)

// peekPendingLua verifies ownership of a pending OAuth state key without
// deleting it so RFC 8628 device-code polling can share state across replicas.
var peekPendingLua = redis.NewScript(`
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
return {'ok', raw}
`)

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

// putAccountWithLimitsLua atomically checks per-workspace, per-user-unverified,
// and optional global caps before inserting an account into its per-workspace
// hash and updating indexes.
//
// KEYS[1]: ws accounts hash (<prefix>accounts:ws:<ws>)
// KEYS[2]: global account->ws index (<prefix>accounts_idx)
// KEYS[3]: active workspaces set (<prefix>workspaces)
// KEYS[4]: ws unverified set (<prefix>unverified:ws:<ws>)
// KEYS[5]: user unverified set (<prefix>unverified:user:<ws>:<user>)
// KEYS[6]: global unverified set (<prefix>accounts_unverified)
// KEYS[7]: legacy global accounts hash (<prefix>accounts)
//
// ARGV[1]: account ID
// ARGV[2]: workspace ID
// ARGV[3]: serialized JSON account
// ARGV[4]: "1" if ModelsVerified else "0"
// ARGV[5]: "1" if OwnerUserID non-empty else "0"
// ARGV[6]: maxPerWorkspace (0 = unlimited)
// ARGV[7]: maxGlobal (0 = unlimited)
// ARGV[8]: maxUnverifiedPerWorkspace (0 = unlimited)
// ARGV[9]: maxUnverifiedPerUser (0 = unlimited)
// ARGV[10]: maxUnverifiedGlobal (0 = unlimited)
var putAccountWithLimitsLua = redis.NewScript(`
local acctID = ARGV[1]
local wsID = ARGV[2]
local raw = ARGV[3]
local isVerified = ARGV[4] == '1'
local hasOwner = ARGV[5] == '1'
local maxPerWs = tonumber(ARGV[6]) or 0
local maxGlobal = tonumber(ARGV[7]) or 0
local maxUnvPerWs = tonumber(ARGV[8]) or 0
local maxUnvPerUser = tonumber(ARGV[9]) or 0
local maxUnvGlobal = tonumber(ARGV[10]) or 0

local exists = redis.call('HEXISTS', KEYS[1], acctID) == 1
if not exists then
  if maxPerWs > 0 and redis.call('HLEN', KEYS[1]) >= maxPerWs then
    return {'quota', 'workspace'}
  end
  if not isVerified then
    if maxUnvPerWs > 0 and redis.call('SCARD', KEYS[4]) >= maxUnvPerWs then
      return {'quota', 'workspace_unverified'}
    end
    if hasOwner and maxUnvPerUser > 0 and redis.call('SCARD', KEYS[5]) >= maxUnvPerUser then
      return {'quota', 'user_unverified'}
    end
    if maxUnvGlobal > 0 and redis.call('SCARD', KEYS[6]) >= maxUnvGlobal then
      return {'quota', 'global_unverified'}
    end
  end
  if maxGlobal > 0 and redis.call('HLEN', KEYS[2]) >= maxGlobal then
    return {'quota', 'global'}
  end
end

redis.call('HSET', KEYS[1], acctID, raw)
redis.call('HSET', KEYS[2], acctID, wsID)
redis.call('SADD', KEYS[3], wsID)
if isVerified then
  redis.call('SREM', KEYS[4], acctID)
  if hasOwner then
    redis.call('SREM', KEYS[5], acctID)
  end
  redis.call('SREM', KEYS[6], acctID)
else
  redis.call('SADD', KEYS[4], acctID)
  if hasOwner then
    redis.call('SADD', KEYS[5], acctID)
  end
  redis.call('SADD', KEYS[6], acctID)
end
redis.call('HDEL', KEYS[7], acctID)
return {'ok', ''}
`)

type wsCacheEntry struct {
	accounts  []*Account
	expiresAt time.Time
}

// RedisStore persists Connected Accounts, workspace pool policies, encrypted
// OAuth client app configs, and TTL-scoped single-use pending OAuth states in
// Redis so state survives restarts and is shared across all gateway replicas.
// Per-workspace reads are cached in-process with a bounded TTL and invalidated
// across replicas via Redis pub/sub.
type RedisStore struct {
	rdb            redis.UniversalClient
	prefix         string
	legacyMigrated atomic.Bool

	// indexesBackfilled is set once this process has seen the backfill marker
	// (or written it), so the workspaces set and the per-workspace and per-user
	// unverified sets also cover accounts stored before those sets existed.
	indexesBackfilled atomic.Bool
	backfillMu        sync.Mutex

	cacheTTL time.Duration
	cacheMu  sync.RWMutex
	wsCache  map[string]wsCacheEntry

	pubSubEnabled bool
	closeOnce     sync.Once
	subMu         sync.Mutex
	activeSub     *redis.PubSub
	subCancel     context.CancelFunc
	subDone       chan struct{}
}

var (
	_ Store                   = (*RedisStore)(nil)
	_ PolicyStore             = (*RedisStore)(nil)
	_ OAuthConfigStore        = (*RedisStore)(nil)
	_ PendingOAuthStore       = (*RedisStore)(nil)
	_ AtomicLimitStore        = (*RedisStore)(nil)
	_ WorkspaceAccountChecker = (*RedisStore)(nil)
	_ StrictCounterStore      = (*RedisStore)(nil)
	_ RefreshCoordinator      = (*RedisStore)(nil)
)

// NewRedisStore creates a Redis-backed durable account pool store under prefix.
func NewRedisStore(rdb redis.UniversalClient, prefix string) (*RedisStore, error) {
	if rdb == nil {
		return nil, fmt.Errorf("%w: redis client is nil", ErrDurableStoreRequired)
	}
	if strings.TrimSpace(prefix) == "" {
		prefix = "agentcc:accountpool:"
	}
	s := &RedisStore{
		rdb:           rdb,
		prefix:        prefix,
		cacheTTL:      defaultRedisCacheTTL,
		wsCache:       make(map[string]wsCacheEntry),
		pubSubEnabled: supportsRedisPubSub(rdb),
	}
	if s.pubSubEnabled {
		subCtx, subCancel := context.WithCancel(context.Background())
		s.subCancel = subCancel
		s.subDone = make(chan struct{})
		go s.runInvalidationSubscriber(subCtx)
	}
	return s, nil
}

// Close stops the background Redis pub/sub invalidation subscriber.
func (s *RedisStore) Close() error {
	if s == nil {
		return nil
	}
	s.closeOnce.Do(func() {
		if s.subCancel != nil {
			s.subCancel()
		}
		s.subMu.Lock()
		sub := s.activeSub
		s.activeSub = nil
		s.subMu.Unlock()
		if sub != nil {
			_ = sub.Close()
		}
		if s.subDone != nil {
			<-s.subDone
		}
	})
	return nil
}

// SetCacheTTL overrides the per-workspace in-process cache TTL (for tests).
func (s *RedisStore) SetCacheTTL(ttl time.Duration) {
	s.cacheMu.Lock()
	s.cacheTTL = ttl
	s.wsCache = make(map[string]wsCacheEntry)
	s.cacheMu.Unlock()
}

// IsDurable reports that RedisStore persists outside pod memory.
func (s *RedisStore) IsDurable() bool {
	return s != nil && s.rdb != nil
}

func (s *RedisStore) accountsHashKey() string             { return s.prefix + "accounts" }
func (s *RedisStore) wsAccountsHashKey(ws string) string  { return s.prefix + "accounts:ws:" + ws }
func (s *RedisStore) accountsIndexHashKey() string        { return s.prefix + "accounts_idx" }
func (s *RedisStore) workspacesSetKey() string            { return s.prefix + "workspaces" }
func (s *RedisStore) unverifiedSetKey() string            { return s.prefix + "accounts_unverified" }
func (s *RedisStore) wsUnverifiedSetKey(ws string) string { return s.prefix + "unverified:ws:" + ws }
func (s *RedisStore) userUnverifiedSetKey(ws, u string) string {
	return s.prefix + "unverified:user:" + ws + ":" + u
}
func (s *RedisStore) invalidationChannel() string         { return s.prefix + "events:ws_changed" }
func (s *RedisStore) refreshLeaderKey() string            { return s.prefix + "refresh_leader" }
func (s *RedisStore) indexesBackfillMarkerKey() string    { return s.prefix + "schema:ws_indexes_v1" }
func (s *RedisStore) policiesHashKey() string             { return s.prefix + "policies" }
func (s *RedisStore) oauthConfigHashKey(ws string) string { return s.prefix + "oauth_cfg:" + ws }
func (s *RedisStore) pendingKey(state string) string      { return s.prefix + "pending:" + state }
func (s *RedisStore) pendingIndexKey() string             { return s.prefix + "pending_idx" }

func (s *RedisStore) ctx() (context.Context, context.CancelFunc) {
	return context.WithTimeout(context.Background(), redisOpTimeout)
}

func (s *RedisStore) runInvalidationSubscriber(ctx context.Context) {
	defer close(s.subDone)
	for {
		if ctx.Err() != nil {
			return
		}
		sub := s.rdb.Subscribe(ctx, s.invalidationChannel())
		s.subMu.Lock()
		if ctx.Err() != nil {
			s.subMu.Unlock()
			_ = sub.Close()
			return
		}
		s.activeSub = sub
		s.subMu.Unlock()

		ch := sub.Channel()
		closed := false
		for !closed {
			select {
			case <-ctx.Done():
				_ = sub.Close()
				return
			case msg, ok := <-ch:
				if !ok {
					closed = true
					break
				}
				if msg != nil {
					s.invalidateWorkspace(strings.TrimSpace(msg.Payload))
				}
			}
		}
		s.subMu.Lock()
		if s.activeSub == sub {
			s.activeSub = nil
		}
		s.subMu.Unlock()
		_ = sub.Close()
		select {
		case <-ctx.Done():
			return
		case <-time.After(250 * time.Millisecond):
		}
	}
}

func (s *RedisStore) invalidateWorkspace(ws string) {
	s.cacheMu.Lock()
	if ws == "" || ws == "*" {
		s.wsCache = make(map[string]wsCacheEntry)
	} else {
		delete(s.wsCache, ws)
	}
	s.cacheMu.Unlock()
}

func supportsRedisPubSub(rdb redis.UniversalClient) bool {
	switch rdb.(type) {
	case *redis.Client, *redis.ClusterClient, *redis.Ring:
		return true
	default:
		return false
	}
}

func (s *RedisStore) publishWorkspaceChange(ws string) {
	if ws == "" {
		ws = "*"
	}
	s.invalidateWorkspace(ws)
	if !s.pubSubEnabled {
		return
	}
	ctx, cancel := s.ctx()
	defer cancel()
	_ = s.rdb.Publish(ctx, s.invalidationChannel(), ws).Err()
}

func (s *RedisStore) getCachedWorkspace(ws string) ([]*Account, bool) {
	if ws == "" {
		return nil, false
	}
	s.cacheMu.RLock()
	entry, ok := s.wsCache[ws]
	s.cacheMu.RUnlock()
	if !ok || time.Now().After(entry.expiresAt) {
		return nil, false
	}
	return entry.accounts, true
}

func (s *RedisStore) setCachedWorkspace(ws string, accounts []*Account) {
	if ws == "" {
		return
	}
	s.cacheMu.Lock()
	ttl := s.cacheTTL
	if ttl > 0 {
		cp := make([]*Account, len(accounts))
		for i, a := range accounts {
			cp[i] = cloneAccount(a)
		}
		s.wsCache[ws] = wsCacheEntry{
			accounts:  cp,
			expiresAt: time.Now().Add(ttl),
		}
	}
	s.cacheMu.Unlock()
}

// migrateLegacyAccountsOnceErr lazily moves any pre-existing accounts stored in
// the legacy global hash (<prefix>accounts) into per-workspace hashes
// (<prefix>accounts:ws:<workspace_id>) and indexes. Returns any Redis error so
// quota-enforcing paths fail closed.
func (s *RedisStore) migrateLegacyAccountsOnceErr() error {
	if s.legacyMigrated.Load() {
		return nil
	}
	ctx, cancel := s.ctx()
	defer cancel()
	n, err := s.rdb.HLen(ctx, s.accountsHashKey()).Result()
	if err != nil {
		return err
	}
	if n == 0 {
		s.legacyMigrated.Store(true)
		return nil
	}
	vals, err := s.rdb.HGetAll(ctx, s.accountsHashKey()).Result()
	if err != nil {
		return err
	}
	_, err = s.rdb.TxPipelined(ctx, func(p redis.Pipeliner) error {
		for id, raw := range vals {
			var a Account
			if uErr := json.Unmarshal([]byte(raw), &a); uErr != nil || a.ID == "" {
				continue
			}
			p.HSet(ctx, s.wsAccountsHashKey(a.WorkspaceID), a.ID, raw)
			p.HSet(ctx, s.accountsIndexHashKey(), a.ID, a.WorkspaceID)
			if a.WorkspaceID != "" {
				p.SAdd(ctx, s.workspacesSetKey(), a.WorkspaceID)
			}
			if a.ModelsVerified {
				p.SRem(ctx, s.unverifiedSetKey(), a.ID)
				p.SRem(ctx, s.wsUnverifiedSetKey(a.WorkspaceID), a.ID)
				if a.OwnerUserID != "" {
					p.SRem(ctx, s.userUnverifiedSetKey(a.WorkspaceID, a.OwnerUserID), a.ID)
				}
			} else {
				p.SAdd(ctx, s.unverifiedSetKey(), a.ID)
				p.SAdd(ctx, s.wsUnverifiedSetKey(a.WorkspaceID), a.ID)
				if a.OwnerUserID != "" {
					p.SAdd(ctx, s.userUnverifiedSetKey(a.WorkspaceID, a.OwnerUserID), a.ID)
				}
			}
			p.HDel(ctx, s.accountsHashKey(), id)
		}
		return nil
	})
	if err != nil {
		return err
	}
	s.legacyMigrated.Store(true)
	s.invalidateWorkspace("*")
	return nil
}

func (s *RedisStore) migrateLegacyAccountsOnce() {
	_ = s.migrateLegacyAccountsOnceErr()
}

// ensureWorkspaceIndexesErr runs the legacy-hash migration and then, once per
// deployment, backfills the workspaces set and the per-workspace and per-user
// unverified sets from the per-workspace hashes. Accounts written by the
// earlier per-workspace store sit only in accounts:ws:<ws>, accounts_idx and
// accounts_unverified; without this backfill they would not count toward the
// unverified caps and their workspaces would drop out of leader refreshes.
// Only the paths that read those sets call it, so request-path reads
// (HasWorkspaceAccounts, List, Get) never wait on the walk. Errors are
// returned so quota checks fail closed.
func (s *RedisStore) ensureWorkspaceIndexesErr() error {
	if err := s.migrateLegacyAccountsOnceErr(); err != nil {
		return err
	}
	if s.indexesBackfilled.Load() {
		return nil
	}
	s.backfillMu.Lock()
	defer s.backfillMu.Unlock()
	if s.indexesBackfilled.Load() {
		return nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), redisIndexBackfillTimeout)
	defer cancel()
	_, err := s.rdb.Get(ctx, s.indexesBackfillMarkerKey()).Result()
	if err == nil {
		s.indexesBackfilled.Store(true)
		return nil
	}
	if !errors.Is(err, redis.Nil) {
		return fmt.Errorf("checking account index backfill marker: %w", err)
	}
	idx, err := s.rdb.HGetAll(ctx, s.accountsIndexHashKey()).Result()
	if err != nil {
		return fmt.Errorf("reading account index for backfill: %w", err)
	}
	seen := make(map[string]struct{}, len(idx))
	wss := make([]string, 0, len(idx))
	for _, ws := range idx {
		if ws == "" {
			continue
		}
		if _, ok := seen[ws]; ok {
			continue
		}
		seen[ws] = struct{}{}
		wss = append(wss, ws)
	}
	sort.Strings(wss)
	for _, ws := range wss {
		if err := s.backfillWorkspaceIndexes(ctx, ws); err != nil {
			return fmt.Errorf("backfilling account indexes for workspace %s: %w", ws, err)
		}
	}
	if err := s.rdb.Set(ctx, s.indexesBackfillMarkerKey(), time.Now().UTC().Format(time.RFC3339), 0).Err(); err != nil {
		return fmt.Errorf("writing account index backfill marker: %w", err)
	}
	s.indexesBackfilled.Store(true)
	return nil
}

// backfillWorkspaceIndexes adds ws to the workspaces set and each unverified
// account in its hash to the per-workspace, per-user and global unverified
// sets. It WATCHes the workspace hash, so a concurrent create, update or
// delete makes it retry instead of re-adding a verified or deleted account.
func (s *RedisStore) backfillWorkspaceIndexes(ctx context.Context, ws string) error {
	hashKey := s.wsAccountsHashKey(ws)
	for attempt := 0; attempt < redisIndexBackfillRetries; attempt++ {
		err := s.rdb.Watch(ctx, func(tx *redis.Tx) error {
			vals, err := tx.HGetAll(ctx, hashKey).Result()
			if err != nil {
				return err
			}
			if len(vals) == 0 {
				return nil
			}
			_, err = tx.TxPipelined(ctx, func(p redis.Pipeliner) error {
				p.SAdd(ctx, s.workspacesSetKey(), ws)
				for id, raw := range vals {
					var a Account
					if uErr := json.Unmarshal([]byte(raw), &a); uErr != nil || a.ID == "" || a.ID != id {
						continue
					}
					if a.ModelsVerified {
						continue
					}
					p.SAdd(ctx, s.unverifiedSetKey(), id)
					p.SAdd(ctx, s.wsUnverifiedSetKey(ws), id)
					if a.OwnerUserID != "" {
						p.SAdd(ctx, s.userUnverifiedSetKey(ws, a.OwnerUserID), id)
					}
				}
				return nil
			})
			return err
		}, hashKey)
		if errors.Is(err, redis.TxFailedErr) {
			continue
		}
		return err
	}
	return fmt.Errorf("concurrent writes kept changing workspace %s during index backfill", ws)
}

// HasWorkspaceAccounts reports whether workspaceID has at least one stored
// account, serving zero-account orgs from the in-process TTL cache with zero
// Redis reads on repeat traffic and failing closed on backend errors.
func (s *RedisStore) HasWorkspaceAccounts(workspaceID string) (bool, error) {
	if workspaceID == "" {
		return false, nil
	}
	if cached, ok := s.getCachedWorkspace(workspaceID); ok {
		return len(cached) > 0, nil
	}
	if err := s.migrateLegacyAccountsOnceErr(); err != nil {
		return false, err
	}
	ctx, cancel := s.ctx()
	defer cancel()
	n, err := s.rdb.HLen(ctx, s.wsAccountsHashKey(workspaceID)).Result()
	if err != nil {
		return false, err
	}
	if n == 0 {
		s.setCachedWorkspace(workspaceID, nil)
		return false, nil
	}
	return true, nil
}

// CountErr returns the number of stored accounts for workspaceID (or global
// when empty) in O(1), surfacing any Redis error so callers can fail closed.
func (s *RedisStore) CountErr(workspaceID string) (int, error) {
	if err := s.migrateLegacyAccountsOnceErr(); err != nil {
		return 0, err
	}
	ctx, cancel := s.ctx()
	defer cancel()
	if workspaceID != "" {
		n, err := s.rdb.HLen(ctx, s.wsAccountsHashKey(workspaceID)).Result()
		if err != nil {
			return 0, err
		}
		return int(n), nil
	}
	n, err := s.rdb.HLen(ctx, s.accountsIndexHashKey()).Result()
	if err != nil {
		return 0, err
	}
	return int(n), nil
}

// Count returns the number of stored accounts for workspaceID (or global when empty) in O(1).
func (s *RedisStore) Count(workspaceID string) int {
	n, err := s.CountErr(workspaceID)
	if err != nil {
		return 0
	}
	return n
}

// CountUnverifiedErr returns the number of unverified accounts for workspaceID
// (or global when empty) in O(1), surfacing any Redis error to fail closed.
func (s *RedisStore) CountUnverifiedErr(workspaceID string) (int, error) {
	if err := s.ensureWorkspaceIndexesErr(); err != nil {
		return 0, err
	}
	ctx, cancel := s.ctx()
	defer cancel()
	if workspaceID != "" {
		n, err := s.rdb.SCard(ctx, s.wsUnverifiedSetKey(workspaceID)).Result()
		if err != nil {
			return 0, err
		}
		return int(n), nil
	}
	n, err := s.rdb.SCard(ctx, s.unverifiedSetKey()).Result()
	if err != nil {
		return 0, err
	}
	return int(n), nil
}

// CountUnverifiedByUserErr returns the number of unverified accounts owned by
// ownerUserID inside workspaceID in O(1), failing closed on Redis error.
func (s *RedisStore) CountUnverifiedByUserErr(workspaceID, ownerUserID string) (int, error) {
	if workspaceID == "" || ownerUserID == "" {
		return 0, nil
	}
	if err := s.ensureWorkspaceIndexesErr(); err != nil {
		return 0, err
	}
	ctx, cancel := s.ctx()
	defer cancel()
	n, err := s.rdb.SCard(ctx, s.userUnverifiedSetKey(workspaceID, ownerUserID)).Result()
	if err != nil {
		return 0, err
	}
	return int(n), nil
}

// CountUnverified returns the number of unverified accounts for workspaceID (or global when empty).
func (s *RedisStore) CountUnverified(workspaceID string) int {
	n, err := s.CountUnverifiedErr(workspaceID)
	if err != nil {
		return 0
	}
	return n
}

// ListWorkspaces returns the set of workspace IDs that currently hold at least
// one connected account so background refreshes iterate strictly per workspace.
func (s *RedisStore) ListWorkspaces(ctx context.Context) ([]string, error) {
	if err := s.ensureWorkspaceIndexesErr(); err != nil {
		return nil, err
	}
	if ctx == nil {
		var cancel context.CancelFunc
		ctx, cancel = s.ctx()
		defer cancel()
	}
	wss, err := s.rdb.SMembers(ctx, s.workspacesSetKey()).Result()
	if err != nil {
		return nil, err
	}
	if len(wss) == 0 {
		// Backfill from accounts_idx if upgraded from an earlier per-workspace schema.
		idx, idxErr := s.rdb.HGetAll(ctx, s.accountsIndexHashKey()).Result()
		if idxErr != nil {
			return nil, idxErr
		}
		seen := make(map[string]struct{}, len(idx))
		for _, ws := range idx {
			if ws == "" {
				continue
			}
			if _, ok := seen[ws]; !ok {
				seen[ws] = struct{}{}
				wss = append(wss, ws)
			}
		}
		if len(wss) > 0 {
			members := make([]any, len(wss))
			for i, ws := range wss {
				members[i] = ws
			}
			_ = s.rdb.SAdd(ctx, s.workspacesSetKey(), members...).Err()
		}
	}
	sort.Strings(wss)
	return wss, nil
}

// TryAcquireRefreshLeader atomically elects a single leader replica for a
// refresh window using Redis SET NX PX.
func (s *RedisStore) TryAcquireRefreshLeader(ctx context.Context, ownerID string, ttl time.Duration) (bool, error) {
	if strings.TrimSpace(ownerID) == "" {
		return false, ErrInvalidInput
	}
	if ttl <= 0 {
		ttl = 30 * time.Second
	}
	if ctx == nil {
		var cancel context.CancelFunc
		ctx, cancel = s.ctx()
		defer cancel()
	}
	return s.rdb.SetNX(ctx, s.refreshLeaderKey(), ownerID, ttl).Result()
}

// List returns all accounts belonging to workspaceID (or all accounts when workspaceID == "").
// Per-workspace calls read ONLY that workspace's Redis hash and serve repeat reads
// from the bounded in-process TTL cache (invalidated across replicas via pub/sub).
func (s *RedisStore) List(workspaceID string) []*Account {
	if workspaceID != "" {
		if cached, ok := s.getCachedWorkspace(workspaceID); ok {
			if len(cached) == 0 {
				return nil
			}
			out := make([]*Account, len(cached))
			for i, a := range cached {
				out[i] = cloneAccount(a)
			}
			return out
		}
	}
	s.migrateLegacyAccountsOnce()
	ctx, cancel := s.ctx()
	defer cancel()

	var rawEntries []string
	if workspaceID != "" {
		vals, err := s.rdb.HGetAll(ctx, s.wsAccountsHashKey(workspaceID)).Result()
		if err != nil {
			return nil
		}
		if len(vals) == 0 {
			s.setCachedWorkspace(workspaceID, nil)
			return nil
		}
		rawEntries = make([]string, 0, len(vals))
		for _, raw := range vals {
			rawEntries = append(rawEntries, raw)
		}
	} else {
		wss, err := s.ListWorkspaces(ctx)
		if err != nil || len(wss) == 0 {
			return nil
		}
		for _, ws := range wss {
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
	if workspaceID != "" {
		s.setCachedWorkspace(workspaceID, out)
	}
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

// PutWithLimits atomically enforces per-workspace, per-user-unverified, and
// optional global caps in Redis Lua before inserting acct. Fails closed on any
// Redis error.
func (s *RedisStore) PutWithLimits(acct *Account, limits AccountLimits) error {
	if acct == nil || acct.ID == "" {
		return ErrInvalidInput
	}
	if err := s.ensureWorkspaceIndexesErr(); err != nil {
		return fmt.Errorf("storing account in redis: %w", err)
	}
	raw, err := json.Marshal(acct)
	if err != nil {
		return fmt.Errorf("encoding account: %w", err)
	}
	isVerified := "0"
	if acct.ModelsVerified {
		isVerified = "1"
	}
	hasOwner := "0"
	userUnvKey := s.userUnverifiedSetKey(acct.WorkspaceID, "_none_")
	if acct.OwnerUserID != "" {
		hasOwner = "1"
		userUnvKey = s.userUnverifiedSetKey(acct.WorkspaceID, acct.OwnerUserID)
	}
	ctx, cancel := s.ctx()
	defer cancel()
	res, err := putAccountWithLimitsLua.Run(
		ctx,
		s.rdb,
		[]string{
			s.wsAccountsHashKey(acct.WorkspaceID),
			s.accountsIndexHashKey(),
			s.workspacesSetKey(),
			s.wsUnverifiedSetKey(acct.WorkspaceID),
			userUnvKey,
			s.unverifiedSetKey(),
			s.accountsHashKey(),
		},
		acct.ID,
		acct.WorkspaceID,
		string(raw),
		isVerified,
		hasOwner,
		strconv.Itoa(limits.MaxPerWorkspace),
		strconv.Itoa(limits.MaxGlobal),
		strconv.Itoa(limits.MaxUnverifiedPerWorkspace),
		strconv.Itoa(limits.MaxUnverifiedPerUser),
		strconv.Itoa(limits.MaxUnverifiedGlobal),
	).StringSlice()
	if err != nil {
		return fmt.Errorf("storing account in redis: %w", err)
	}
	if len(res) >= 2 && res[0] == "quota" {
		switch res[1] {
		case "workspace":
			return fmt.Errorf("%w: workspace connected account limit reached (%d)", ErrQuotaExceeded, limits.MaxPerWorkspace)
		case "workspace_unverified":
			return fmt.Errorf("%w: workspace unverified connected account limit reached (%d)", ErrQuotaExceeded, limits.MaxUnverifiedPerWorkspace)
		case "user_unverified":
			return fmt.Errorf("%w: user unverified connected account limit reached (%d)", ErrQuotaExceeded, limits.MaxUnverifiedPerUser)
		case "global_unverified":
			return fmt.Errorf("%w: global unverified connected account limit reached (%d)", ErrQuotaExceeded, limits.MaxUnverifiedGlobal)
		case "global":
			return fmt.Errorf("%w: global connected account limit reached (%d)", ErrQuotaExceeded, limits.MaxGlobal)
		default:
			return ErrQuotaExceeded
		}
	}
	s.publishWorkspaceChange(acct.WorkspaceID)
	return nil
}

// Put inserts or replaces an account in its per-workspace Redis hash.
func (s *RedisStore) Put(acct *Account) error {
	return s.PutWithLimits(acct, AccountLimits{})
}

// Update reads, mutates, and persists an account using optimistic WATCH/MULTI/EXEC retry
// scoped strictly to the account's per-workspace Redis hash.
func (s *RedisStore) Update(id string, fn func(*Account) error) (*Account, error) {
	if id == "" || fn == nil {
		return nil, ErrInvalidInput
	}
	if err := s.migrateLegacyAccountsOnceErr(); err != nil {
		return nil, err
	}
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
				if ws != "" {
					p.SAdd(ctx, s.workspacesSetKey(), ws)
				}
				if cur.OwnerUserID != "" && cur.OwnerUserID != cp.OwnerUserID {
					p.SRem(ctx, s.userUnverifiedSetKey(ws, cur.OwnerUserID), id)
				}
				if cp.ModelsVerified {
					p.SRem(ctx, s.unverifiedSetKey(), id)
					p.SRem(ctx, s.wsUnverifiedSetKey(ws), id)
					if cp.OwnerUserID != "" {
						p.SRem(ctx, s.userUnverifiedSetKey(ws, cp.OwnerUserID), id)
					}
				} else {
					p.SAdd(ctx, s.unverifiedSetKey(), id)
					p.SAdd(ctx, s.wsUnverifiedSetKey(ws), id)
					if cp.OwnerUserID != "" {
						p.SAdd(ctx, s.userUnverifiedSetKey(ws, cp.OwnerUserID), id)
					}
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
		s.publishWorkspaceChange(ws)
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
	if err := s.migrateLegacyAccountsOnceErr(); err != nil {
		return false, fmt.Errorf("deleting account from redis: %w", err)
	}
	ctx, cancel := s.ctx()
	defer cancel()
	ws, idxErr := s.rdb.HGet(ctx, s.accountsIndexHashKey(), id).Result()
	var ownerUserID string
	if idxErr == nil && ws != "" {
		if raw, gErr := s.rdb.HGet(ctx, s.wsAccountsHashKey(ws), id).Result(); gErr == nil {
			var existing Account
			if json.Unmarshal([]byte(raw), &existing) == nil {
				ownerUserID = existing.OwnerUserID
			}
		}
	}
	var wsDelCmd *redis.IntCmd
	var legacyDelCmd *redis.IntCmd
	_, err := s.rdb.TxPipelined(ctx, func(p redis.Pipeliner) error {
		if idxErr == nil && ws != "" {
			wsDelCmd = p.HDel(ctx, s.wsAccountsHashKey(ws), id)
			p.SRem(ctx, s.wsUnverifiedSetKey(ws), id)
			if ownerUserID != "" {
				p.SRem(ctx, s.userUnverifiedSetKey(ws, ownerUserID), id)
			}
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
	if idxErr == nil && ws != "" {
		if rem, rErr := s.rdb.HLen(ctx, s.wsAccountsHashKey(ws)).Result(); rErr == nil && rem == 0 {
			_ = s.rdb.SRem(ctx, s.workspacesSetKey(), ws).Err()
		}
		s.publishWorkspaceChange(ws)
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

// DeleteOAuthClientConfig removes a persisted workspace OAuth client config from Redis.
func (s *RedisStore) DeleteOAuthClientConfig(workspaceID, provider string) error {
	if workspaceID == "" || provider == "" {
		return ErrInvalidInput
	}
	ctx, cancel := s.ctx()
	defer cancel()
	return s.rdb.HDel(ctx, s.oauthConfigHashKey(workspaceID), provider).Err()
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

// UpdatePendingIfExists atomically updates an existing pending OAuth state in
// Redis while preserving its TTL. Returns (false, nil) if the key no longer
// exists so deleted or consumed states are never resurrected.
func (s *RedisStore) UpdatePendingIfExists(entry StoredPendingOAuth) (bool, error) {
	if entry.State == "" {
		return false, ErrInvalidInput
	}
	raw, err := json.Marshal(entry)
	if err != nil {
		return false, fmt.Errorf("encoding pending oauth state: %w", err)
	}
	ctx, cancel := s.ctx()
	defer cancel()
	res, err := updatePendingIfExistsLua.Run(
		ctx,
		s.rdb,
		[]string{s.pendingKey(entry.State)},
		string(raw),
	).Int64()
	if err != nil {
		return false, fmt.Errorf("updating pending oauth state in redis: %w", err)
	}
	return res == 1, nil
}

// PeekPendingOwned verifies workspace & owner ownership and returns the pending
// OAuth state from Redis without deleting it (used for RFC 8628 device-code polling).
func (s *RedisStore) PeekPendingOwned(state, workspaceID, ownerUserID string, _ time.Time) (StoredPendingOAuth, bool, error) {
	if state == "" {
		return StoredPendingOAuth{}, false, nil
	}
	ctx, cancel := s.ctx()
	defer cancel()
	res, err := peekPendingLua.Run(
		ctx,
		s.rdb,
		[]string{s.pendingKey(state), s.pendingIndexKey()},
		workspaceID,
		ownerUserID,
		state,
	).StringSlice()
	if err != nil {
		return StoredPendingOAuth{}, false, fmt.Errorf("reading pending oauth state in redis: %w", err)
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
		return entry, true, nil
	default:
		return StoredPendingOAuth{}, false, nil
	}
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

// addQuotaUsageScript adds the tokens and the dollars of one booking, both or neither, and
// returns the two totals. The Redis client sends a command again when it had no answer, and
// Redis can have run it by then: a booking whose marker is there adds nothing.
// KEYS: day usage, month usage, marker. ARGV: tokens, usd, life of the marker (s).
var addQuotaUsageScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[3]) == 0 then
  if ARGV[1] ~= '0' then
    redis.call('INCRBY', KEYS[1], ARGV[1])
    redis.call('EXPIRE', KEYS[1], 48 * 3600)
  end
  if ARGV[2] ~= '0' then
    redis.call('INCRBYFLOAT', KEYS[2], ARGV[2])
    redis.call('EXPIRE', KEYS[2], 35 * 24 * 3600)
  end
  redis.call('SET', KEYS[3], '1', 'EX', ARGV[3])
end
return {redis.call('GET', KEYS[1]) or '0', redis.call('GET', KEYS[2]) or '0'}
`)

// quotaBookingLife is how long the marker of a booking stays, in seconds: a minute more than
// the client can take to send it for the last time (see bookingLife in redisstate).
func (s *RedisStore) quotaBookingLife() int64 {
	timeout := 2 * time.Second
	if rdb, ok := s.rdb.(*redis.Client); ok {
		timeout = max(timeout, rdb.Options().ReadTimeout)
	}
	return int64((time.Minute + 2*redisOpTimeout + 12*timeout).Seconds())
}

// IncrementQuotaUsage atomically increments daily token and monthly USD usage in Redis
// so caps are enforced consistently across all gateway replicas and restarts.
func (s *RedisStore) IncrementQuotaUsage(accountID, dayKey, monthKey string, tokens int64, usd float64) (int64, float64, bool) {
	if accountID == "" || dayKey == "" || monthKey == "" {
		return 0, 0, false
	}
	ctx, cancel := s.ctx()
	defer cancel()

	day := s.quotaDayKey(accountID, dayKey)
	totals, err := addQuotaUsageScript.Run(ctx, s.rdb,
		[]string{day, s.quotaMonthKey(accountID, monthKey), s.prefix + "quota:sent:{" + day + "}:" + rand.Text()},
		max(tokens, 0), max(usd, 0), s.quotaBookingLife(),
	).StringSlice()
	if err != nil || len(totals) != 2 {
		return 0, 0, false
	}
	daily, dayErr := strconv.ParseInt(totals[0], 10, 64)
	monthly, monthErr := strconv.ParseFloat(totals[1], 64)
	return daily, monthly, dayErr == nil && monthErr == nil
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
// headroom, records the reservation, all in one atomic step. Expired reservations are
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
