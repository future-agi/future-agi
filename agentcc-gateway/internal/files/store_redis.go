package files

import (
	"context"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

const (
	defaultRedisOpTimeout         = 5 * time.Second
	maxExpiredFileIndexPruneBatch = 64
)

// redisBackend persists uploaded files in Redis so every gateway replica can
// read, list, download, and delete them. Metadata and binary content share the
// {id} hash tag so uploads and deletes run atomically on one Redis Cluster slot:
//
//	{id}:meta        hash   org_id, meta (JSON models.FileObject)
//	{id}:data        string raw file bytes
//	index:all        zset   all file IDs scored by created_at (Unix ms)
//	index:org:{org}  zset   file IDs for org (or "" for unscoped files)
type redisBackend struct {
	client *redisstate.Client
	prefix string
	ttl    time.Duration
	exec   func(fn func(rdb redis.UniversalClient) error) error
}

func newRedisBackend(client *redisstate.Client, prefix string, ttl time.Duration) *redisBackend {
	b := &redisBackend{
		client: client,
		prefix: prefix,
		ttl:    ttl,
	}
	if client != nil {
		b.exec = client.Do
	}
	return b
}

func (b *redisBackend) metaKey(id string) string        { return b.prefix + "{" + id + "}:meta" }
func (b *redisBackend) dataKey(id string) string        { return b.prefix + "{" + id + "}:data" }
func (b *redisBackend) allIndexKey() string             { return b.prefix + "index:all" }
func (b *redisBackend) orgIndexKey(orgID string) string { return b.prefix + "index:org:" + orgID }
func (b *redisBackend) expIndexKey() string             { return b.prefix + "index:exp" }

func fileExpMember(id, orgID string) string {
	return id + ":" + orgID
}

func splitFileExpMember(member string) (id, orgID string) {
	id, orgID, _ = strings.Cut(member, ":")
	return id, orgID
}

func (b *redisBackend) pruneExpired(ctx context.Context, nowMs int64) {
	var expired []string
	if err := b.do("prune_exp_fetch", func(rdb redis.UniversalClient) error {
		got, err := rdb.ZRangeByScore(ctx, b.expIndexKey(), &redis.ZRangeBy{
			Min:   "-inf",
			Max:   strconv.FormatInt(nowMs, 10),
			Count: maxExpiredFileIndexPruneBatch,
		}).Result()
		if err != nil {
			return err
		}
		expired = got
		return nil
	}); err != nil || len(expired) == 0 {
		return
	}

	expMembers := make([]any, 0, len(expired))
	allIDs := make([]any, 0, len(expired))
	byOrg := make(map[string][]any)
	for _, m := range expired {
		expMembers = append(expMembers, m)
		id, orgID := splitFileExpMember(m)
		if id != "" {
			allIDs = append(allIDs, id)
			byOrg[orgID] = append(byOrg[orgID], id)
		}
	}

	_ = b.do("prune_exp_rem", func(rdb redis.UniversalClient) error {
		pipe := rdb.Pipeline()
		pipe.ZRem(ctx, b.expIndexKey(), expMembers...)
		if len(allIDs) > 0 {
			pipe.ZRem(ctx, b.allIndexKey(), allIDs...)
		}
		for orgID, ids := range byOrg {
			pipe.ZRem(ctx, b.orgIndexKey(orgID), ids...)
		}
		_, err := pipe.Exec(ctx)
		return err
	})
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

var (
	// fileUploadScript writes metadata and content with matching TTL in one step.
	fileUploadScript = redis.NewScript(`
redis.call('HSET', KEYS[1], 'org_id', ARGV[1], 'meta', ARGV[2])
redis.call('SET', KEYS[2], ARGV[3])
local ttl = tonumber(ARGV[4])
if ttl > 0 then
  redis.call('PEXPIRE', KEYS[1], ttl)
  redis.call('PEXPIRE', KEYS[2], ttl)
end
return 1
`)
	// fileDeleteScript enforces org isolation and removes metadata and content atomically.
	fileDeleteScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return {0, ''} end
local stored_org = redis.call('HGET', KEYS[1], 'org_id') or ''
if stored_org ~= '' and ARGV[1] ~= '' and stored_org ~= ARGV[1] then
  return {0, ''}
end
redis.call('DEL', KEYS[1], KEYS[2])
return {1, stored_org}
`)
)

func (b *redisBackend) upload(f *StoredFile) error {
	metaJSON, err := json.Marshal(f.Meta)
	if err != nil {
		return &StoreError{Op: "upload"}
	}
	ttlMs := b.ttl.Milliseconds()
	if b.ttl > 0 && ttlMs <= 0 {
		ttlMs = 1
	}

	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	if err := b.do("upload", func(rdb redis.UniversalClient) error {
		return fileUploadScript.Run(ctx, rdb,
			[]string{b.metaKey(f.Meta.ID), b.dataKey(f.Meta.ID)},
			f.OrgID, string(metaJSON), f.Content, ttlMs,
		).Err()
	}); err != nil {
		return err
	}

	nowMs := time.Now().UnixMilli()
	score := float64(nowMs)
	if err := b.do("upload_index", func(rdb redis.UniversalClient) error {
		pipe := rdb.Pipeline()
		pipe.ZAdd(ctx, b.allIndexKey(), redis.Z{Score: score, Member: f.Meta.ID})
		pipe.ZAdd(ctx, b.orgIndexKey(f.OrgID), redis.Z{Score: score, Member: f.Meta.ID})
		if ttlMs > 0 {
			expScore := float64(nowMs + ttlMs)
			pipe.ZAdd(ctx, b.expIndexKey(), redis.Z{Score: expScore, Member: fileExpMember(f.Meta.ID, f.OrgID)})
		}
		_, pipeErr := pipe.Exec(ctx)
		return pipeErr
	}); err != nil {
		// Best-effort rollback so an unindexed file is not left orphaned.
		_ = b.do("upload_rollback", func(rdb redis.UniversalClient) error {
			return rdb.Del(ctx, b.metaKey(f.Meta.ID), b.dataKey(f.Meta.ID)).Err()
		})
		return err
	}
	b.pruneExpired(ctx, nowMs)
	return nil
}

func (b *redisBackend) get(id, orgID string) (*StoredFile, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var result *StoredFile
	err := b.do("get", func(rdb redis.UniversalClient) error {
		fields, err := rdb.HGetAll(ctx, b.metaKey(id)).Result()
		if err != nil {
			return err
		}
		if len(fields) == 0 {
			return nil
		}
		storedOrg := fields["org_id"]
		if storedOrg != "" && orgID != "" && storedOrg != orgID {
			return nil
		}
		var meta models.FileObject
		if err := json.Unmarshal([]byte(fields["meta"]), &meta); err != nil {
			return err
		}
		data, err := rdb.Get(ctx, b.dataKey(id)).Bytes()
		if errors.Is(err, redis.Nil) {
			// File expired between metadata and content reads; treat as not found.
			return nil
		}
		if err != nil {
			return err
		}
		result = &StoredFile{
			Meta:    meta,
			OrgID:   storedOrg,
			Content: data,
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return result, nil
}

func (b *redisBackend) list(orgID, purpose string) ([]models.FileObject, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var ids []string
	if err := b.do("list_ids", func(rdb redis.UniversalClient) error {
		if orgID == "" {
			got, err := rdb.ZRevRange(ctx, b.allIndexKey(), 0, -1).Result()
			if err != nil {
				return err
			}
			ids = got
			return nil
		}
		orgIDs, err := rdb.ZRevRange(ctx, b.orgIndexKey(orgID), 0, -1).Result()
		if err != nil {
			return err
		}
		unscopedIDs, err := rdb.ZRevRange(ctx, b.orgIndexKey(""), 0, -1).Result()
		if err != nil {
			return err
		}
		seen := make(map[string]struct{}, len(orgIDs)+len(unscopedIDs))
		for _, id := range orgIDs {
			seen[id] = struct{}{}
			ids = append(ids, id)
		}
		for _, id := range unscopedIDs {
			if _, ok := seen[id]; !ok {
				seen[id] = struct{}{}
				ids = append(ids, id)
			}
		}
		return nil
	}); err != nil {
		return nil, err
	}

	if len(ids) == 0 {
		return nil, nil
	}

	var result []models.FileObject
	var stale []string
	var orphanedMeta []string
	var staleExp []any
	if err := b.do("list_meta", func(rdb redis.UniversalClient) error {
		pipe := rdb.Pipeline()
		metaCmds := make([]*redis.MapStringStringCmd, len(ids))
		dataCmds := make([]*redis.IntCmd, len(ids))
		for i, id := range ids {
			metaCmds[i] = pipe.HGetAll(ctx, b.metaKey(id))
			dataCmds[i] = pipe.Exists(ctx, b.dataKey(id))
		}
		if _, err := pipe.Exec(ctx); err != nil {
			return err
		}
		for i, cmd := range metaCmds {
			fields, err := cmd.Result()
			if err != nil {
				return err
			}
			dataExists, err := dataCmds[i].Result()
			if err != nil {
				return err
			}
			if len(fields) == 0 || dataExists == 0 {
				stale = append(stale, ids[i])
				if len(fields) > 0 {
					orphanedMeta = append(orphanedMeta, b.metaKey(ids[i]))
					staleExp = append(staleExp, fileExpMember(ids[i], fields["org_id"]))
				} else {
					staleExp = append(staleExp, fileExpMember(ids[i], orgID))
				}
				continue
			}
			storedOrg := fields["org_id"]
			if storedOrg != "" && orgID != "" && storedOrg != orgID {
				continue
			}
			var meta models.FileObject
			if err := json.Unmarshal([]byte(fields["meta"]), &meta); err != nil {
				continue
			}
			if purpose != "" && meta.Purpose != purpose {
				continue
			}
			result = append(result, meta)
		}
		return nil
	}); err != nil {
		return nil, err
	}

	if len(stale) > 0 {
		members := make([]any, len(stale))
		for i, id := range stale {
			members[i] = id
		}
		_ = b.do("list_prune", func(rdb redis.UniversalClient) error {
			pipe := rdb.Pipeline()
			pipe.ZRem(ctx, b.allIndexKey(), members...)
			pipe.ZRem(ctx, b.orgIndexKey(orgID), members...)
			if orgID != "" {
				pipe.ZRem(ctx, b.orgIndexKey(""), members...)
			}
			if len(staleExp) > 0 {
				pipe.ZRem(ctx, b.expIndexKey(), staleExp...)
			}
			for _, k := range orphanedMeta {
				pipe.Del(ctx, k)
			}
			_, err := pipe.Exec(ctx)
			return err
		})
	}

	return result, nil
}

func (b *redisBackend) delete(id, orgID string) (bool, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var deleted bool
	var storedOrg string
	if err := b.do("delete", func(rdb redis.UniversalClient) error {
		res, err := fileDeleteScript.Run(ctx, rdb,
			[]string{b.metaKey(id), b.dataKey(id)},
			orgID,
		).Slice()
		if err != nil {
			return err
		}
		if len(res) >= 1 {
			if code, ok := res[0].(int64); ok && code == 1 {
				deleted = true
			}
		}
		if len(res) >= 2 {
			storedOrg, _ = res[1].(string)
		}
		return nil
	}); err != nil {
		return false, err
	}

	if deleted {
		_ = b.do("delete_index", func(rdb redis.UniversalClient) error {
			pipe := rdb.Pipeline()
			pipe.ZRem(ctx, b.allIndexKey(), id)
			pipe.ZRem(ctx, b.orgIndexKey(storedOrg), id)
			pipe.ZRem(ctx, b.expIndexKey(), fileExpMember(id, storedOrg))
			_, err := pipe.Exec(ctx)
			return err
		})
		b.pruneExpired(ctx, time.Now().UnixMilli())
	}
	return deleted, nil
}

func (b *redisBackend) count() (int, error) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()

	var ids []string
	if err := b.do("count_ids", func(rdb redis.UniversalClient) error {
		got, err := rdb.ZRange(ctx, b.allIndexKey(), 0, -1).Result()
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
	var orphanKeys []string
	if err := b.do("count_exists", func(rdb redis.UniversalClient) error {
		pipe := rdb.Pipeline()
		cmds := make([]*redis.IntCmd, len(ids))
		for i, id := range ids {
			cmds[i] = pipe.Exists(ctx, b.metaKey(id), b.dataKey(id))
		}
		if _, err := pipe.Exec(ctx); err != nil {
			return err
		}
		for i, cmd := range cmds {
			n, err := cmd.Result()
			if err != nil {
				return err
			}
			if n == 2 {
				live++
			} else {
				stale = append(stale, ids[i])
				if n == 1 {
					orphanKeys = append(orphanKeys, b.metaKey(ids[i]), b.dataKey(ids[i]))
				}
			}
		}
		return nil
	}); err != nil {
		return 0, err
	}

	if len(stale) > 0 {
		_ = b.do("count_prune", func(rdb redis.UniversalClient) error {
			pipe := rdb.Pipeline()
			pipe.ZRem(ctx, b.allIndexKey(), stale...)
			for _, k := range orphanKeys {
				pipe.Del(ctx, k)
			}
			_, err := pipe.Exec(ctx)
			return err
		})
	}
	b.pruneExpired(ctx, time.Now().UnixMilli())
	return live, nil
}
