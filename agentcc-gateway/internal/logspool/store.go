package logspool

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// Defaults for the spool's bounds.
const (
	DefaultMaxBytes = 64 << 20
	// Slack kept after a batch's budget period ends, and the hard outer bound
	// on a batch's age (the usage consumer's lateness window).
	PeriodSlack = 72 * time.Hour
	MaxAge      = 35 * 24 * time.Hour
	LeaseTTL    = 30 * time.Second
)

// Drop reasons, the logspool_dropped_batches label.
const (
	ReasonSize    = "size"
	ReasonAge     = "age"
	ReasonMAC     = "mac"
	ReasonRefused = "refused"
)

// ErrTooLarge is why a batch larger than the whole spool is not spooled.
var ErrTooLarge = errors.New("logspool: batch is larger than the spool")

// Store is the spool in the gateway's Redis. Every key is the operator's
// prefix plus a fixed name: no organisation, key or request id is ever in a
// key name. Writes, removals and evictions are single Lua scripts.
type Store struct {
	client   *redisstate.Client
	prefix   string
	period   string
	maxBytes int64
	now      func() time.Time
}

// NewStore returns the spool under prefix (the gateway's Redis key prefix)
// for budgets of period (the seed period: daily, weekly, monthly or total).
func NewStore(client *redisstate.Client, prefix, period string, maxBytes int64) *Store {
	if maxBytes <= 0 {
		maxBytes = DefaultMaxBytes
	}
	if period == "" {
		period = "monthly"
	}
	return &Store{client: client, prefix: prefix + "logspool:v1:", period: period, maxBytes: maxBytes, now: time.Now}
}

func (s *Store) key(name string) string { return s.prefix + name }

// keys of the spool: batches by id, ids by spool time, ids delivered but not
// yet removed, each batch's spend and expiry, the byte count, the ids of the
// batches that the webhook surely does not have, the lease. Any other one is in doubt
// (Batch.Unsure), also when a replica of an older version stored it: that does not
// know the set. It can leave an id there whose batch is gone (putScript).
func (s *Store) bKey() string     { return s.key("b") }
func (s *Store) tKey() string     { return s.key("t") }
func (s *Store) dKey() string     { return s.key("d") }
func (s *Store) sKey() string     { return s.key("s") }
func (s *Store) bytesKey() string { return s.key("bytes") }
func (s *Store) kKey() string     { return s.key("k") }
func (s *Store) leaseKey() string { return s.key("lease") }
func (s *Store) tombPrefix() string {
	return s.key("tomb:")
}

// meta is what a batch's eviction needs, worked out when it is spooled: its
// expiry and the tombstone lines its spend becomes.
type meta struct {
	ExpireAt int64      `json:"x"`
	Tomb     []tombLine `json:"t"`
}

type tombLine struct {
	Suffix   string  `json:"k"` // period start (unix seconds), or "total"
	Field    string  `json:"f"`
	Cost     float64 `json:"c"`
	ExpireMs int64   `json:"e"` // unix ms
}

const fieldSep = "\x1f"

// flag is b for a script.
func flag(b bool) string {
	if b {
		return "1"
	}
	return "0"
}

func tombField(l SpendLine) string {
	return strings.Join([]string{l.Org, l.KeyID, l.UserID, l.Model}, fieldSep)
}

// window is the budget period a time falls in when budgets are for period, and
// how long spend in it is kept: the period's end plus PeriodSlack, at most
// MaxAge after t.
func window(period string, t time.Time) (suffix string, keepUntil time.Time) {
	start := PeriodStart(period, t)
	hard := t.Add(MaxAge)
	if period == "total" {
		return "total", hard
	}
	end := PeriodEnd(period, start).Add(PeriodSlack)
	if end.After(hard) {
		end = hard
	}
	return strconv.FormatInt(start.Unix(), 10), end
}

func metaOf(period string, b *Batch) meta {
	m := meta{Tomb: []tombLine{}} // [] not null: the scripts walk it
	for _, l := range b.Spend {
		started := l.StartedAt
		if started.IsZero() {
			started = b.SpooledAt
		}
		suffix, until := window(period, started)
		if m.ExpireAt == 0 || until.Unix() > m.ExpireAt {
			m.ExpireAt = until.Unix()
		}
		if l.Cost > 0 && l.Org != "" {
			m.Tomb = append(m.Tomb, tombLine{Suffix: suffix, Field: tombField(l), Cost: l.Cost, ExpireMs: until.UnixMilli()})
		}
	}
	if m.ExpireAt == 0 {
		m.ExpireAt = b.SpooledAt.Add(MaxAge).Unix()
	}
	return m
}

// evictLua removes one batch, folding its spend into the tombstones first
// unless it was delivered or is dropped without spend (keepSpend 0).
// A batch whose spend is kept so is named for an hour (Evicted): it has left the
// spool without being delivered. orgs has whose spend that was, and unread counts
// the batches without it. The hash "lost" counts the same for every gateway, by org,
// and under "" what can be anybody's (Raw.LostOf).
// Shared by the put, evict and remove scripts.
const evictLua = `
local orgs, unread = {}, 0
local function lose(org)
  redis.call('HINCRBY', ARGV[1] .. 'lost', org, 1)
  redis.call('PEXPIRE', ARGV[1] .. 'lost', 3024000000)
end
local function evict(id, keepSpend)
  local j = redis.call('HGET', KEYS[1], id)
  if keepSpend == 1 and redis.call('SISMEMBER', KEYS[3], id) == 0 then
    local m = redis.call('HGET', KEYS[4], id)
    if not m then
      unread = unread + 1
      lose('')
    end
    if m then
      local meta = cjson.decode(m)
      for _, l in ipairs(meta['t'] or {}) do
        local org = string.match(l['f'], '^[^\31]*')
        if not orgs[org] then lose(org) end
        orgs[org] = true
        local k = ARGV[1] .. l['k']
        redis.call('HINCRBYFLOAT', k, l['f'], l['c'])
        local ttl = redis.call('PTTL', k)
        local want = l['e'] - tonumber(ARGV[2])
        if want > 0 and (ttl < 0 or ttl < want) then redis.call('PEXPIRE', k, want) end
      end
    end
    local gone = ARGV[1] .. 'ids'
    redis.call('ZADD', gone, ARGV[2], id .. '@' .. (redis.call('ZSCORE', KEYS[2], id) or ''))
    redis.call('ZREMRANGEBYSCORE', gone, '-inf', tonumber(ARGV[2]) - 3600000)
    redis.call('PEXPIRE', gone, 3600000)
  end
  redis.call('ZREM', KEYS[2], id)
  redis.call('SREM', KEYS[3], id)
  redis.call('HDEL', KEYS[4], id)
  redis.call('SREM', KEYS[6], id)
  if not j then return 0, 0 end
  local recs = 0
  local ok, batch = pcall(cjson.decode, j)
  if ok and type(batch) == 'table' and type(batch['entries']) == 'table' then
    recs = #batch['entries']
  end
  redis.call('HDEL', KEYS[1], id)
  redis.call('DECRBY', KEYS[5], string.len(j))
  return 1, recs
end
`

// KEYS: b, t, d, s, bytes, k. ARGV: tomb prefix, now ms, id, batch, meta, score,
// max bytes, known.
var putScript = redis.NewScript(evictLua + `
local id = ARGV[3]
redis.call('HSET', KEYS[1], id, ARGV[4])
redis.call('HSET', KEYS[4], id, ARGV[5])
redis.call('ZADD', KEYS[2], ARGV[6], id)
if redis.call('SCARD', KEYS[6]) >= redis.call('HLEN', KEYS[1]) then
  for _, k in ipairs(redis.call('SMEMBERS', KEYS[6])) do
    if redis.call('HEXISTS', KEYS[1], k) == 0 then redis.call('SREM', KEYS[6], k) end
  end
end
redis.call(ARGV[8] == '1' and 'SADD' or 'SREM', KEYS[6], id)
local total = redis.call('INCRBY', KEYS[5], string.len(ARGV[4]))
local evicted = 0
local evictedRecords = 0
local max = tonumber(ARGV[7])
while total > max do
  local candidates = redis.call('ZRANGE', KEYS[2], 0, 1)
  local oldest = candidates[1]
  if oldest == id then oldest = candidates[2] end
  if not oldest then break end
  local nb, nr = evict(oldest, 1)
  evicted = evicted + nb
  evictedRecords = evictedRecords + nr
  total = tonumber(redis.call('GET', KEYS[5]) or '0')
end
local out = {evicted, evictedRecords, unread}
for org in pairs(orgs) do out[#out + 1] = org end
return out
`)

// KEYS: b, t, d, s, bytes, k, lease. ARGV: tomb prefix, now ms, id, token, mode.
// mode "deliver": mark delivered, then remove if the lease is held.
// mode "remove": remove without spend (delivered or refused) under the lease.
// mode "evict": remove keeping its spend as tombstones, under the lease.
// mode "drop": remove without spend (a failed MAC) under the lease.
var removeScript = redis.NewScript(evictLua + `
local id, mode = ARGV[3], ARGV[5]
if mode == 'deliver' and redis.call('HEXISTS', KEYS[1], id) == 1 then redis.call('SADD', KEYS[3], id) end
if redis.call('GET', KEYS[7]) ~= ARGV[4] then return -1 end
local keep = 0
if mode == 'evict' then keep = 1 end
local n = evict(id, keep)
if mode == 'drop' and n == 1 then lose('') end
if n == 0 then redis.call('SREM', KEYS[3], id) end
return n
`)

// KEYS: b, bytes, lease, s, t, k. ARGV: id, token, batch, meta, known.
// A part of the batch can have been delivered, so it waits under another name
// from now on (Waiting): that of a spool time one millisecond later.
var updateScript = redis.NewScript(`
if redis.call('GET', KEYS[3]) ~= ARGV[2] then return -1 end
local old = redis.call('HGET', KEYS[1], ARGV[1])
if not old then return 0 end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[3])
redis.call('HSET', KEYS[4], ARGV[1], ARGV[4])
redis.call('INCRBY', KEYS[2], string.len(ARGV[3]) - string.len(old))
redis.call('ZINCRBY', KEYS[5], 1, ARGV[1])
redis.call(ARGV[5] == '1' and 'SADD' or 'SREM', KEYS[6], ARGV[1])
return 1
`)

// KEYS: lease, k. ARGV: id, token.
var sendingScript = redis.NewScript(`
if redis.call('GET', KEYS[1]) ~= ARGV[2] then return -1 end
redis.call('SREM', KEYS[2], ARGV[1])
return 1
`)

var renewScript = redis.NewScript(`
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('PEXPIRE', KEYS[1], ARGV[2]) end
return 0
`)

var releaseScript = redis.NewScript(`
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
`)

func (s *Store) do(ctx context.Context, fn func(rdb redis.UniversalClient) error) error {
	return s.client.Do(fn)
}

// Put spools a sealed batch. Older batches are evicted, oldest first, until
// the spool is within its size; their spend stays as tombstones.
func (s *Store) Put(ctx context.Context, b *Batch) (evicted Evicted, err error) {
	raw, err := json.Marshal(b)
	if err != nil {
		return evicted, err
	}
	if int64(len(raw)) > s.maxBytes {
		return evicted, ErrTooLarge
	}
	m, err := json.Marshal(metaOf(s.period, b))
	if err != nil {
		return evicted, err
	}
	err = s.do(ctx, func(rdb redis.UniversalClient) error {
		res, err := putScript.Run(ctx, rdb, []string{s.bKey(), s.tKey(), s.dKey(), s.sKey(), s.bytesKey(), s.kKey()},
			s.tombPrefix(), s.now().UnixMilli(), b.ID, raw, m, b.SpooledAt.UnixMilli(), s.maxBytes, flag(!b.Unsure)).Slice()
		if err != nil {
			return err
		}
		if len(res) < 3 {
			return fmt.Errorf("logspool: the spool answered %v", res)
		}
		counts := [3]int64{}
		for i := range counts {
			counts[i], _ = res[i].(int64)
		}
		evicted = Evicted{Batches: int(counts[0]), Records: int(counts[1]), Unread: int(counts[2])}
		for _, org := range res[3:] {
			if name, ok := org.(string); ok {
				evicted.addOrg(name)
			}
		}
		return nil
	})
	return evicted, err
}

// redisLease is a random token, renewed while held and released by
// compare-and-delete, so one replica never releases another's.
type redisLease struct {
	store *Store
	token string
}

// Acquire takes the drain lease, or returns nil when another replica holds it.
func (s *Store) Acquire(ctx context.Context) (Lease, error) {
	token, err := randomID()
	if err != nil {
		return nil, err
	}
	var ok bool
	err = s.do(ctx, func(rdb redis.UniversalClient) error {
		var err error
		ok, err = rdb.SetNX(ctx, s.leaseKey(), token, LeaseTTL).Result()
		return err
	})
	if err != nil || !ok {
		return nil, err
	}
	return &redisLease{store: s, token: token}, nil
}

// Renew extends the lease; false when it was lost.
func (l *redisLease) Renew(ctx context.Context) bool {
	var n int
	_ = l.store.do(ctx, func(rdb redis.UniversalClient) error {
		var err error
		n, err = renewScript.Run(ctx, rdb, []string{l.store.leaseKey()}, l.token, LeaseTTL.Milliseconds()).Int()
		return err
	})
	return n == 1
}

// Release gives the lease up if it is still this holder's.
func (l *redisLease) Release(ctx context.Context) {
	_ = l.store.do(ctx, func(rdb redis.UniversalClient) error {
		return releaseScript.Run(ctx, rdb, []string{l.store.leaseKey()}, l.token).Err()
	})
}

// ErrLeaseLost is why a removal under a lease that is no longer held did
// nothing.
var ErrLeaseLost = errors.New("logspool: drain lease lost")

func (l *redisLease) remove(ctx context.Context, id, mode string) (bool, error) {
	s := l.store
	var n int
	err := s.do(ctx, func(rdb redis.UniversalClient) error {
		var err error
		n, err = removeScript.Run(ctx, rdb,
			[]string{s.bKey(), s.tKey(), s.dKey(), s.sKey(), s.bytesKey(), s.kKey(), s.leaseKey()},
			s.tombPrefix(), s.now().UnixMilli(), id, l.token, mode).Int()
		return err
	})
	if err != nil {
		return false, err
	}
	if n < 0 {
		return false, ErrLeaseLost
	}
	return n == 1, nil
}

// Sending marks the batch, so that every replica knows it after a kill of this one.
func (l *redisLease) Sending(ctx context.Context, id string) error {
	s := l.store
	var n int
	err := s.do(ctx, func(rdb redis.UniversalClient) error {
		var err error
		n, err = sendingScript.Run(ctx, rdb, []string{s.leaseKey(), s.kKey()}, id, l.token).Int()
		return err
	})
	if err == nil && n < 0 {
		return ErrLeaseLost
	}
	return err
}

// Delivered marks the batch delivered, in the same script that then removes
// it. A batch marked delivered is never counted as spend again, even when the
// removal could not run (the lease was lost); a later drain removes it.
func (l *redisLease) Delivered(ctx context.Context, id string) error {
	_, err := l.remove(ctx, id, "deliver")
	return err
}

// Remove removes a batch without keeping its spend: delivered, or refused
// for good by the webhook.
func (l *redisLease) Remove(ctx context.Context, id string) error {
	_, err := l.remove(ctx, id, "remove")
	return err
}

// Evict removes a batch that has to go undelivered, keeping its spend as
// tombstones until its period ends.
func (l *redisLease) Evict(ctx context.Context, id string) error {
	_, err := l.remove(ctx, id, "evict")
	return err
}

// Drop removes a batch whose MAC failed: it is never sent or counted.
func (l *redisLease) Drop(ctx context.Context, id string) error {
	_, err := l.remove(ctx, id, "drop")
	return err
}

// Update rewrites a batch under the lease: its attempts, or what is left of it,
// resealed. The spend that an eviction keeps is then that of what is left.
func (l *redisLease) Update(ctx context.Context, b *Batch) error {
	s := l.store
	raw, err := json.Marshal(b)
	if err != nil {
		return err
	}
	m, err := json.Marshal(metaOf(s.period, b))
	if err != nil {
		return err
	}
	var n int
	err = s.do(ctx, func(rdb redis.UniversalClient) error {
		var err error
		n, err = updateScript.Run(ctx, rdb, []string{s.bKey(), s.bytesKey(), s.leaseKey(), s.sKey(), s.tKey(), s.kKey()},
			b.ID, l.token, raw, m, flag(!b.Unsure)).Int()
		return err
	})
	if err == nil && n < 0 {
		return ErrLeaseLost
	}
	return err
}

// Stored is a spooled batch as read back, with whether it was delivered and
// when it expires.
type Stored struct {
	Batch     *Batch
	Delivered bool
	ExpireAt  time.Time
	// Corrupt is set when the stored bytes do not parse; such a batch is
	// dropped like one whose MAC fails.
	Corrupt bool
	ID      string
}

// Oldest returns up to n batches, oldest first.
func (s *Store) Oldest(ctx context.Context, n int) ([]Stored, error) {
	var out []Stored
	err := s.do(ctx, func(rdb redis.UniversalClient) error {
		ids, err := rdb.ZRange(ctx, s.tKey(), 0, int64(n-1)).Result()
		if err != nil || len(ids) == 0 {
			return err
		}
		out, err = s.read(ctx, rdb, ids)
		return err
	})
	return out, err
}

// Unsure names the batches that the webhook may have.
func (s *Store) Unsure(ctx context.Context) ([]string, error) {
	var out []string
	err := s.do(ctx, func(rdb redis.UniversalClient) error {
		waiting, err := rdb.ZRange(ctx, s.tKey(), 0, -1).Result()
		if err != nil || len(waiting) == 0 {
			return err
		}
		known, err := rdb.SMembersMap(ctx, s.kKey()).Result()
		if err != nil {
			return err
		}
		done, err := rdb.SMembersMap(ctx, s.dKey()).Result()
		for _, id := range waiting {
			_, sure := known[id]
			if _, delivered := done[id]; !sure && !delivered {
				out = append(out, id)
			}
		}
		return err
	})
	return out, err
}

// Read returns the batches with these ids.
func (s *Store) Read(ctx context.Context, ids []string) (out []Stored, err error) {
	if len(ids) == 0 {
		return nil, nil
	}
	err = s.do(ctx, func(rdb redis.UniversalClient) error {
		out, err = s.read(ctx, rdb, ids)
		return err
	})
	return out, err
}

// Waiting names the batches that wait to be delivered, by id and spool time.
func (s *Store) Waiting(ctx context.Context) ([]string, error) {
	var out []string
	err := s.do(ctx, func(rdb redis.UniversalClient) error {
		spooled, err := rdb.ZRangeWithScores(ctx, s.tKey(), 0, -1).Result()
		if err != nil || len(spooled) == 0 {
			return err
		}
		done, err := rdb.SMembersMap(ctx, s.dKey()).Result()
		out = undelivered(spooled, done)
		return err
	})
	return out, err
}

// undelivered names the spooled batches that are not marked as delivered.
func undelivered(spooled []redis.Z, done map[string]struct{}) []string {
	var names []string
	for _, z := range spooled {
		if _, delivered := done[z.Member.(string)]; !delivered {
			names = append(names, z.Member.(string)+"@"+strconv.FormatInt(int64(z.Score), 10))
		}
	}
	return names
}

// Snapshot reads the spool's spend.
func (s *Store) Snapshot(ctx context.Context, last *Raw, keys ...[]byte) (*Raw, error) {
	return snapshot(ctx, last, s.look, func(ctx context.Context, names []string) (map[string][]SpendLine, error) {
		ids, name := make([]string, len(names)), map[string]string{}
		for i, n := range names {
			ids[i], _, _ = strings.Cut(n, "@")
			name[ids[i]] = n
		}
		var batches []Stored
		err := s.do(ctx, func(rdb redis.UniversalClient) (err error) {
			batches, err = s.read(ctx, rdb, ids)
			return err
		})
		lines := map[string][]SpendLine{}
		for _, st := range batches {
			lines[name[st.ID]] = countedSpend(st.Batch, keys)
		}
		return lines, err
	})
}

// look reads, at one moment, which batches wait, which were dropped undelivered
// in the last hour, and the tombstones of the current budget period.
func (s *Store) look(ctx context.Context) (*Raw, error) {
	r := &Raw{unsure: map[string]bool{}, TombStart: PeriodStart(s.period, s.now())}
	err := s.do(ctx, func(rdb redis.UniversalClient) error {
		tx := rdb.TxPipeline()
		spooled, done := tx.ZRangeWithScores(ctx, s.tKey(), 0, -1), tx.SMembersMap(ctx, s.dKey())
		dropped, tombs := tx.ZRange(ctx, s.tombPrefix()+"ids", 0, -1), tx.HGetAll(ctx, s.tombKey(r.TombStart))
		known, lost := tx.SMembersMap(ctx, s.kKey()), tx.HGetAll(ctx, s.tombPrefix()+"lost")
		if _, err := tx.Exec(ctx); err != nil {
			return err
		}
		r.lost = lost.Val()
		r.waiting, r.dropped = undelivered(spooled.Val(), done.Val()), dropped.Val()
		for _, name := range r.waiting {
			id, _, _ := strings.Cut(name, "@")
			if _, sure := known.Val()[id]; !sure {
				r.unsure[name] = true
			}
		}
		var err error
		r.Tombs, err = tombstones(tombs.Val())
		return err
	})
	if err != nil {
		return nil, err
	}
	return r, nil
}

// All returns every spooled batch.
func (s *Store) All(ctx context.Context) ([]Stored, error) {
	var out []Stored
	err := s.do(ctx, func(rdb redis.UniversalClient) error {
		ids, err := rdb.ZRange(ctx, s.tKey(), 0, -1).Result()
		if err != nil || len(ids) == 0 {
			return err
		}
		out, err = s.read(ctx, rdb, ids)
		return err
	})
	return out, err
}

func (s *Store) read(ctx context.Context, rdb redis.UniversalClient, ids []string) ([]Stored, error) {
	pipe := rdb.Pipeline()
	raws, metas := pipe.HMGet(ctx, s.bKey(), ids...), pipe.HMGet(ctx, s.sKey(), ids...)
	delivered := pipe.SMembersMap(ctx, s.dKey())
	// Of these batches only: a start reads thousands of them, a few at a time, and
	// the set can name them all.
	known := make([]*redis.BoolCmd, len(ids))
	for i, id := range ids {
		known[i] = pipe.SIsMember(ctx, s.kKey(), id)
	}
	if _, err := pipe.Exec(ctx); err != nil {
		return nil, err
	}
	out := make([]Stored, 0, len(ids))
	for i, id := range ids {
		raw, ok := raws.Val()[i].(string)
		if !ok {
			continue // removed meanwhile
		}
		_, done := delivered.Val()[id]
		st := Stored{ID: id, Delivered: done}
		var b Batch
		if err := json.Unmarshal([]byte(raw), &b); err != nil || b.ID != id {
			st.Corrupt = true
		} else {
			b.Unsure = !known[i].Val()
			st.Batch = &b
		}
		if m, ok := metas.Val()[i].(string); ok {
			var mm meta
			if json.Unmarshal([]byte(m), &mm) == nil && mm.ExpireAt > 0 {
				st.ExpireAt = time.Unix(mm.ExpireAt, 0)
			}
		}
		out = append(out, st)
	}
	return out, nil
}

func (s *Store) tombKey(start time.Time) string {
	if s.period == "total" {
		return s.tombPrefix() + "total"
	}
	return s.tombPrefix() + strconv.FormatInt(start.Unix(), 10)
}

// tombstones parses the spend kept from dropped batches for a budget period:
// field (org, key id, user id, model) to cost.
func tombstones(vals map[string]string) (map[string]float64, error) {
	out := make(map[string]float64, len(vals))
	for f, v := range vals {
		c, err := strconv.ParseFloat(v, 64)
		if err != nil {
			return nil, fmt.Errorf("logspool: tombstone %q: %w", f, err)
		}
		out[f] = c
	}
	return out, nil
}

// KeepRefused keeps nothing: the Redis that the replicas share is no place for
// logs that nobody reads. It only notes whose they are (Raw.LostOf).
func (s *Store) KeepRefused(ctx context.Context, entries []json.RawMessage) (string, error) {
	orgs := map[string]bool{}
	for _, entry := range entries {
		line, _ := SpendOf(entry) // without an org it can be anybody's
		orgs[line.Org] = true
	}
	return "", s.do(ctx, func(rdb redis.UniversalClient) error {
		pipe, lost := rdb.TxPipeline(), s.tombPrefix()+"lost"
		for org := range orgs {
			pipe.HIncrBy(ctx, lost, org, 1)
		}
		pipe.PExpire(ctx, lost, MaxAge)
		_, err := pipe.Exec(ctx)
		return err
	})
}

// Stats are the spool's gauges.
type Stats struct {
	Pending int64
	Bytes   int64
	Oldest  time.Time
}

// Stats reads the spool's size and the age of its oldest batch.
func (s *Store) Stats(ctx context.Context) (Stats, error) {
	var st Stats
	err := s.do(ctx, func(rdb redis.UniversalClient) error {
		n, err := rdb.ZCard(ctx, s.tKey()).Result()
		if err != nil {
			return err
		}
		st.Pending = n
		if b, err := rdb.Get(ctx, s.bytesKey()).Int64(); err == nil {
			st.Bytes = b
		} else if !errors.Is(err, redis.Nil) {
			return err
		}
		oldest, err := rdb.ZRangeWithScores(ctx, s.tKey(), 0, 0).Result()
		if err != nil {
			return err
		}
		if len(oldest) == 1 {
			st.Oldest = time.UnixMilli(int64(oldest[0].Score))
		}
		return nil
	})
	return st, err
}

// Period is the budget period the spool keeps spend for.
func (s *Store) Period() string { return s.period }
