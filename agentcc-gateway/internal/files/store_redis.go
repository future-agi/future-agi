package files

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"strconv"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

const (
	// defaultRedisOpTimeout is also the most that an upload takes.
	defaultRedisOpTimeout         = 5 * time.Second
	removedMarkFor                = 2 * time.Minute
	maxExpiredFileIndexPruneBatch = 64
)

// redisBackend persists uploaded files in Redis so every gateway replica can
// read, list, download, and delete them. Metadata and binary content share the
// {id} hash tag so uploads and deletes run atomically on one Redis Cluster slot:
//
//	{id}:meta        hash   org_id, meta (JSON models.FileObject)
//	{id}:data        string raw file bytes
//	{id}:removed     string there for two minutes after a removal or a rollback
//	index:all        zset   all file IDs scored by created_at (Unix ms)
//	index:org:{org}  zset   file IDs for org (or "" for unscoped files)
//
// An organization's stored bytes are counted under its own {org:<id>} hash
// tag, so the quota check and the reservation run atomically on one slot:
//
//	usage:{org:<id>}:sizes     hash    file ID -> bytes
//	usage:{org:<id>}:expiries  zset    file IDs scored by expiry (Unix ms)
//	usage:{org:<id>}:total     string  bytes of the files still counted
//	usage:{org:<id>}:refused   string  there while the store takes no file of it
//
// An upload is counted there before its content is stored, and until that is
// gone again: sizes names every file of the organization (removeOrg).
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
func (b *redisBackend) removedKey(id string) string     { return b.prefix + "{" + id + "}:removed" }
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

// usageKeys are orgID's quota keys: sizes, expiries and total, in that order.
func (b *redisBackend) usageKeys(orgID string) []string {
	tag := b.prefix + "usage:{org:" + orgID + "}:"
	return []string{tag + "sizes", tag + "expiries", tag + "total"}
}

func (b *redisBackend) refusedKey(orgID string) string {
	return b.prefix + "usage:{org:" + orgID + "}:refused"
}

// refuse is Store.RefuseOrg.
func (b *redisBackend) refuse(orgID string, refuse bool) error {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()
	return b.do("refuse", func(rdb redis.UniversalClient) error {
		if refuse {
			return fileRefuseScript.Run(ctx, rdb, []string{b.refusedKey(orgID)}, statedir.RefuseFor.Milliseconds()).Err()
		}
		return rdb.Del(ctx, b.refusedKey(orgID)).Err()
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
	// It returns 0 and stores nothing when removeOrg was there first.
	// KEYS: meta, data, removed.
	fileUploadScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[3]) == 1 then return 0 end
redis.call('HSET', KEYS[1], 'org_id', ARGV[1], 'meta', ARGV[2])
redis.call('SET', KEYS[2], ARGV[3])
local ttl = tonumber(ARGV[4])
if ttl > 0 then
  redis.call('PEXPIRE', KEYS[1], ttl)
  redis.call('PEXPIRE', KEYS[2], ttl)
end
return 1
`)
	// fileDeleteScript enforces strict org isolation and removes metadata and content atomically.
	fileDeleteScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[1]) == 0 then return {0, ''} end
local stored_org = redis.call('HGET', KEYS[1], 'org_id') or ''
if stored_org ~= ARGV[1] then
  return {0, ''}
end
redis.call('DEL', KEYS[1], KEYS[2])
return {1, stored_org}
`)
	// fileRemoveScript removes metadata and content, returns 1 when they were
	// there, and keeps an upload that is still running from storing them (again).
	// It returns -1 and changes nothing when the file is another organization's.
	// Redis at its memory limit lets a script write once it has removed something,
	// or tried to: DEL is the first write, here and in fileRefuseScript.
	// KEYS: meta, data, removed. ARGV: org_id, how long in ms.
	fileRemoveScript = redis.NewScript(`
local owner = redis.call('HGET', KEYS[1], 'org_id')
if owner and owner ~= ARGV[1] then return -1 end
local n = redis.call('DEL', KEYS[1], KEYS[2])
redis.call('SET', KEYS[3], 1, 'PX', ARGV[2])
if n > 0 then return 1 end
return 0
`)
	// fileRefuseScript makes the store take no file of an organization.
	// KEYS: refused. ARGV: how long, in ms.
	fileRefuseScript = redis.NewScript(`
redis.call('DEL', KEYS[1])
redis.call('SET', KEYS[1], 1, 'PX', ARGV[1])
return 1
`)
	// fileReserveScript counts a file against its organization's quota. It
	// first drops files whose expiry has passed, then reserves ARGV[2] bytes
	// for file ARGV[1] only if the total stays within ARGV[5]. Returns 1 when
	// reserved, 0 when the organization's storage is full and -1 when the store
	// takes no file of it. The client sends it again when an answer is late: a
	// file that is counted already is not counted twice.
	// KEYS: sizes, expiries, total, refused. ARGV: id, bytes, expires_at_ms,
	// now_ms, max_org_bytes, ttl_ms.
	fileReserveScript = redis.NewScript(`
if redis.call('EXISTS', KEYS[4]) == 1 then return -1 end
local now = tonumber(ARGV[4])
local expired = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', now)
for _, id in ipairs(expired) do
  local n = redis.call('HGET', KEYS[1], id)
  if n then
    redis.call('HDEL', KEYS[1], id)
    redis.call('DECRBY', KEYS[3], n)
  end
end
if #expired > 0 then
  redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
end
if redis.call('HEXISTS', KEYS[1], ARGV[1]) == 1 then return 1 end
local used = tonumber(redis.call('GET', KEYS[3]) or '0')
if used < 0 then used = 0 end
local size = tonumber(ARGV[2])
if used + size > tonumber(ARGV[5]) then
  return 0
end
redis.call('HSET', KEYS[1], ARGV[1], size)
redis.call('ZADD', KEYS[2], ARGV[3], ARGV[1])
redis.call('SET', KEYS[3], used + size)
local ttl = tonumber(ARGV[6])
redis.call('PEXPIRE', KEYS[1], ttl)
redis.call('PEXPIRE', KEYS[2], ttl)
redis.call('PEXPIRE', KEYS[3], ttl)
return 1
`)
	// fileReleaseScript stops counting file ARGV[1] against its organization.
	// KEYS: sizes, expiries, total.
	fileReleaseScript = redis.NewScript(`
redis.call('ZREM', KEYS[2], ARGV[1])
local n = redis.call('HGET', KEYS[1], ARGV[1])
if not n then return 0 end
redis.call('HDEL', KEYS[1], ARGV[1])
if redis.call('DECRBY', KEYS[3], n) <= 0 then
  redis.call('DEL', KEYS[3])
end
return 1
`)
)

// reserve counts size bytes of f (its content and the metadata stored with
// it) against its organization's quota of maxOrgBytes. It returns
// ErrOrgStorageFull when they do not fit, and errOwnerRemoved while the store
// takes no file of the organization.
func (b *redisBackend) reserve(ctx context.Context, f *StoredFile, size, maxOrgBytes, ttlMs int64) error {
	now := time.Now().UnixMilli()
	var answer int
	if err := b.do("upload_reserve", func(rdb redis.UniversalClient) (err error) {
		answer, err = fileReserveScript.Run(ctx, rdb, append(b.usageKeys(f.OrgID), b.refusedKey(f.OrgID)),
			f.Meta.ID, size, now+ttlMs, now, maxOrgBytes, ttlMs,
		).Int()
		return err
	}); err != nil {
		return err
	}
	switch answer {
	case 1:
		return nil
	case -1:
		return errOwnerRemoved
	}
	return ErrOrgStorageFull
}

var errOwnerRemoved = fmt.Errorf("file store upload: %w", statedir.ErrOwnerRemoved)

// release stops counting file id against orgID's quota. It runs on its own
// deadline, since the write it follows may have failed by running out of its
// own, and not through the circuit breaker, which that failure may just have
// opened. It is best effort: a count it misses is dropped when the file's
// expiry passes, and the miss is logged (without file, org or backend detail).
func (b *redisBackend) release(orgID, id string) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()
	run := func(rdb redis.UniversalClient) error {
		return fileReleaseScript.Run(ctx, rdb, b.usageKeys(orgID), id).Err()
	}
	var err error
	if b.client != nil {
		err = run(b.client.Redis())
	} else {
		err = b.do("upload_release", run)
	}
	if err != nil {
		slog.Warn("file store quota release failed; the file's bytes count against its organization until the file expires")
	}
}

// upload stores f. It first counts the file's bytes against its organization's
// quota and returns ErrOrgStorageFull, storing nothing, when maxOrgBytes > 0 and
// they do not fit.
func (b *redisBackend) upload(f *StoredFile, maxOrgBytes int64) error {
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

	if maxOrgBytes <= 0 {
		maxOrgBytes = math.MaxInt64
	}
	if err := b.reserve(ctx, f, int64(len(f.Content)+len(metaJSON)), maxOrgBytes, ttlMs); err != nil {
		var se *StoreError
		if errors.As(err, &se) && !se.CircuitOpen {
			// The script ran or may have run, its reply lost: give the
			// reservation back (a no-op if none was made). An open
			// breaker never reached Redis.
			b.release(f.OrgID, f.Meta.ID)
		}
		return err
	}

	stored := 0
	if err := b.do("upload", func(rdb redis.UniversalClient) (err error) {
		stored, err = fileUploadScript.Run(ctx, rdb,
			[]string{b.metaKey(f.Meta.ID), b.dataKey(f.Meta.ID), b.removedKey(f.Meta.ID)},
			f.OrgID, string(metaJSON), f.Content, ttlMs,
		).Int()
		return err
	}); err != nil || stored == 0 {
		// The script may have run even though its reply was lost.
		b.rollback(f)
		return cmp.Or(err, errOwnerRemoved)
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
		b.rollback(f)
		return err
	}
	// A removal may have taken the file before it was listed.
	var refused int64
	if err := b.do("upload_refused", func(rdb redis.UniversalClient) (err error) {
		refused, err = rdb.Exists(ctx, b.refusedKey(f.OrgID)).Result()
		return err
	}); err != nil || refused > 0 {
		b.rollback(f)
		return cmp.Or(err, errOwnerRemoved)
	}
	b.pruneExpired(ctx, nowMs)
	return nil
}

// rollback removes a file whose upload failed part-way, and gives back its
// bytes. Like release, it runs on its own deadline and not through the circuit
// breaker: a write the server applied but whose reply was lost would otherwise
// stay stored until it expires. That write may even come after the rollback, so
// it leaves the mark of a removal. A file that it cannot remove stays counted.
func (b *redisBackend) rollback(f *StoredFile) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
	defer cancel()
	del := func(rdb redis.UniversalClient) error {
		if _, err := b.removeContent(ctx, rdb, f.Meta.ID, f.OrgID); err != nil {
			return err
		}
		// An id without content that stays listed goes with the next look at the list.
		_ = b.unlist(ctx, rdb, f.Meta.ID, f.OrgID)
		return nil
	}
	var err error
	if b.client != nil {
		err = del(b.client.Redis())
	} else {
		err = b.do("upload_rollback", del)
	}
	if err != nil {
		slog.Warn("file store upload rollback failed; the partial file stays until it expires")
		return
	}
	b.release(f.OrgID, f.Meta.ID)
}

// removeContent removes the content of file id of orgID. It returns 1 when it was
// there, 0 when not, and -1 when the file is another organization's and stays.
func (b *redisBackend) removeContent(ctx context.Context, rdb redis.UniversalClient, id, orgID string) (int, error) {
	return fileRemoveScript.Run(ctx, rdb,
		[]string{b.metaKey(id), b.dataKey(id), b.removedKey(id)}, orgID, removedMarkFor.Milliseconds()).Int()
}

// unlist takes file id of orgID out of the indexes.
func (b *redisBackend) unlist(ctx context.Context, rdb redis.UniversalClient, id, orgID string) error {
	pipe := rdb.Pipeline()
	pipe.ZRem(ctx, b.allIndexKey(), id)
	pipe.ZRem(ctx, b.orgIndexKey(orgID), id)
	pipe.ZRem(ctx, b.expIndexKey(), fileExpMember(id, orgID))
	_, err := pipe.Exec(ctx)
	return err
}

// removeOrg removes every file of orgID and returns how many there were. It goes
// by the count and by the list. Call refuse first: an upload that began before
// that is counted already, and stores nothing once its mark is here.
func (b *redisBackend) removeOrg(orgID string) (removed int, _ error) {
	each := func(op string, fn func(ctx context.Context, rdb redis.UniversalClient) error) error {
		ctx, cancel := context.WithTimeout(context.Background(), defaultRedisOpTimeout)
		defer cancel()
		return b.do(op, func(rdb redis.UniversalClient) error { return fn(ctx, rdb) })
	}
	ids := map[string]bool{}
	if err := each("remove_ids", func(ctx context.Context, rdb redis.UniversalClient) error {
		counted, err := rdb.HKeys(ctx, b.usageKeys(orgID)[0]).Result()
		if err != nil {
			return err
		}
		listed, err := rdb.ZRange(ctx, b.orgIndexKey(orgID), 0, -1).Result()
		for _, id := range append(counted, listed...) {
			ids[id] = true
		}
		return err
	}); err != nil {
		return 0, err
	}
	for id := range ids {
		if err := each("remove", func(ctx context.Context, rdb redis.UniversalClient) error {
			there, err := b.removeContent(ctx, rdb, id, orgID)
			if err != nil {
				return err
			}
			if there < 0 {
				// Not its file: only the id goes, out of this organization's list.
				err = rdb.ZRem(ctx, b.orgIndexKey(orgID), id).Err()
			} else {
				removed += there
				err = b.unlist(ctx, rdb, id, orgID)
			}
			if err != nil {
				return err
			}
			// Last, so that a removal that is cut off finds the file again.
			return fileReleaseScript.Run(ctx, rdb, b.usageKeys(orgID), id).Err()
		}); err != nil {
			return removed, err
		}
	}
	return removed, nil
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
		if storedOrg != orgID {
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
		got, err := rdb.ZRevRange(ctx, b.orgIndexKey(orgID), 0, -1).Result()
		if err != nil {
			return err
		}
		ids = got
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
			if storedOrg != orgID {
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
			return b.unlist(ctx, rdb, id, storedOrg)
		})
		b.pruneExpired(ctx, time.Now().UnixMilli())
		// A deleted file's bytes stop counting against its organization.
		b.release(storedOrg, id)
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
