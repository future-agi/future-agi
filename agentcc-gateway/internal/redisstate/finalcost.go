package redisstate

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
)

// FinalCostStore is finalcost.Store in Redis, shared by all replicas. All its keys
// have one hash tag, because the limit and the order are over all organizations:
//
//	mc:{final_cost}:due     sorted set, call -> when it is due (ms)
//	mc:{final_cost}:calls   hash, call -> finalcost.Record as JSON
//	mc:{final_cost}:claims  hash, call -> token of the worker that has it
//	mc:{final_cost}:orgs    hash, organization -> how many of its calls wait
//	mc:{final_cost}:saved   hash, call -> when it was saved (ms)
//	mc:{final_cost}:pauses  hash, provider -> no lookup before (ms)
//
// A call is its organization, a line feed and its hold id.
//
// A claim moves the call's due time to the end of the lease. So a call whose worker
// is gone is due again by itself.
type FinalCostStore struct {
	redis   *ManagedCreditStore // for its timeout and its errors
	keys    []string
	marks   []string // the keys of CallMarkStore, for Save
	version int      // finalcost.RecordVersion, but in tests
}

var _ finalcost.Store = (*FinalCostStore)(nil)

// NewFinalCostStore returns the store over client. prefix is "" in a gateway.
func NewFinalCostStore(client *Client, prefix string) *FinalCostStore {
	s := finalCostStore(client, prefix, "mc:{final_cost}:")
	s.marks = s.redis.markKeys()
	return s
}

func finalCostStore(client *Client, prefix, name string) *FinalCostStore {
	base := prefix + name
	return &FinalCostStore{redis: NewManagedCreditStore(client, prefix), keys: []string{base + "due", base + "calls", base + "claims", base + "orgs", base + "saved", base + "pauses"},
		version: finalcost.RecordVersion}
}

func finalCostCall(r finalcost.Record) string { return r.OrgID + "\n" + r.HoldID }

// eval runs script, whose reply is an integer.
func (s *FinalCostStore) eval(ctx context.Context, script *redis.Script, args ...any) (int64, error) {
	return s.evalOn(ctx, script, s.keys, args...)
}

func (s *FinalCostStore) evalOn(ctx context.Context, script *redis.Script, keys []string, args ...any) (n int64, err error) {
	err = s.redis.run(ctx, func(ctx context.Context, rdb redis.UniversalClient) error {
		n, err = script.Run(ctx, rdb, keys, args...).Int64()
		return err
	})
	return n, err
}

// KEYS: those of the store and, from the seventh, those of the marks.
// ARGV: call, record, due, most calls, most calls of one organization, now.
var finalCostSave = redis.NewScript(`
local function end_mark()
  redis.call('ZREM', KEYS[7], ARGV[1])
  for i = 8, #KEYS do redis.call('HDEL', KEYS[i], ARGV[1]) end
end
if redis.call('HEXISTS', KEYS[2], ARGV[1]) == 1 then end_mark() return 1 end
local org = string.match(ARGV[1], '^[^\n]*')
if tonumber(redis.call('HGET', KEYS[4], org) or 0) >= tonumber(ARGV[5]) then return -1 end
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[4]) then return 0 end
redis.call('HINCRBY', KEYS[4], org, 1)
redis.call('HSET', KEYS[2], ARGV[1], ARGV[2])
redis.call('HSET', KEYS[5], ARGV[1], ARGV[6])
redis.call('ZADD', KEYS[1], ARGV[3], ARGV[1])
end_mark()
return 1
`)

// Save implements finalcost.Store.
func (s *FinalCostStore) Save(ctx context.Context, rec finalcost.Record, due time.Time, limits finalcost.Limits) error {
	if err := validOrg(rec.OrgID); err != nil {
		return err
	}
	rec.Version = s.version
	raw, err := json.Marshal(rec)
	if err != nil {
		return err
	}
	saved, err := s.evalOn(ctx, finalCostSave, slices.Concat(s.keys, s.marks), finalCostCall(rec), raw, due.UnixMilli(), limits.Pending, limits.PendingPerOrg, rec.EndedAt.UnixMilli())
	if err == nil && saved < 0 {
		return finalcost.ErrOrgFull
	}
	if err == nil && saved == 0 {
		return finalcost.ErrFull
	}
	return err
}

// ARGV: now, end of the lease, token.
var finalCostClaim = redis.NewScript(`
local call = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, 1)[1]
if not call then return false end
redis.call('ZADD', KEYS[1], ARGV[2], call)
redis.call('HSET', KEYS[3], call, ARGV[3])
return {call, redis.call('HGET', KEYS[2], call) or '', redis.call('HGET', KEYS[5], call) or '0'}
`)

// Claim implements finalcost.Store.
func (s *FinalCostStore) Claim(ctx context.Context, now, leaseEnd time.Time) (*finalcost.Claim, error) {
	token := rand.Text()
	var reply []string // the call, its record and when it was saved
	err := s.redis.run(ctx, func(ctx context.Context, rdb redis.UniversalClient) error {
		var err error
		reply, err = finalCostClaim.Run(ctx, rdb, s.keys, now.UnixMilli(), leaseEnd.UnixMilli(), token).StringSlice()
		if err == redis.Nil {
			return nil
		}
		return err
	})
	if err != nil || len(reply) != 3 {
		return nil, err
	}
	c := &finalcost.Claim{Token: token}
	if err := json.Unmarshal([]byte(reply[1]), &c.Record); err != nil || finalCostCall(c.Record) != reply[0] {
		return nil, s.putBack(ctx, reply, token, now, damagedRetry, finalcost.Record{})
	}
	if c.Version > s.version {
		return nil, s.putBack(ctx, reply, token, now, newerRetry, c.Record)
	}
	return c, s.redis.run(ctx, func(ctx context.Context, rdb redis.UniversalClient) error {
		ms, err := rdb.HGet(ctx, s.keys[5], c.Provider).Int64()
		if err == redis.Nil {
			return nil
		}
		c.PausedUntil = time.UnixMilli(ms)
		return err
	})
}

// ARGV: provider, end of the pause. The hash lives as long as its longest pause.
var finalCostPause = redis.NewScript(`
local until_ms = tonumber(ARGV[2])
if until_ms <= tonumber(redis.call('HGET', KEYS[6], ARGV[1]) or 0) then return 0 end
redis.call('HSET', KEYS[6], ARGV[1], ARGV[2])
for _, other in ipairs(redis.call('HVALS', KEYS[6])) do until_ms = math.max(until_ms, tonumber(other)) end
redis.call('PEXPIREAT', KEYS[6], string.format('%.0f', until_ms))
return 1
`)

// Pause implements finalcost.Store.
func (s *FinalCostStore) Pause(ctx context.Context, provider string, until time.Time) error {
	_, err := s.eval(ctx, finalCostPause, provider, until.UnixMilli())
	return err
}

const (
	newerRetry   = 5 * time.Second // the next claim can be that of a newer gateway
	damagedRetry = time.Hour
)

// putBack makes a claimed call that this gateway cannot read due again after wait, or
// removes it at the age at which no gateway may settle it any more. rec is what is
// known of it.
func (s *FinalCostStore) putBack(ctx context.Context, reply []string, token string, now time.Time, wait time.Duration, rec finalcost.Record) error {
	call, saved := reply[0], reply[2]
	if wait == damagedRetry {
		slog.Error("final cost: the record of a call that waits is damaged", "call", call, "record", fmt.Sprintf("%.500q", reply[1]))
	}
	ms, _ := strconv.ParseInt(saved, 10, 64)
	if now.Sub(time.UnixMilli(ms)) > finalcost.MaxAge {
		rec.OrgID, rec.HoldID, _ = strings.Cut(call, "\n")
		finalcost.LogDropped(rec, "no gateway could read its record")
		_, err := s.eval(ctx, finalCostEnd, call, token)
		return errors.Join(finalcost.ErrNotReadable, err)
	}
	_, err := s.eval(ctx, finalCostUpdate, call, token, reply[1], now.Add(wait).UnixMilli())
	return errors.Join(finalcost.ErrNotReadable, err)
}

// ARGV: call, token, record, due.
var finalCostUpdate = redis.NewScript(`
if redis.call('HGET', KEYS[3], ARGV[1]) ~= ARGV[2] then return 0 end
redis.call('HSET', KEYS[2], ARGV[1], ARGV[3])
redis.call('ZADD', KEYS[1], ARGV[4], ARGV[1])
return 1
`)

// Update implements finalcost.Store.
func (s *FinalCostStore) Update(ctx context.Context, c *finalcost.Claim, due time.Time) error {
	raw, err := json.Marshal(c.Record)
	if err != nil {
		return err
	}
	return s.owned(s.eval(ctx, finalCostUpdate, finalCostCall(c.Record), c.Token, raw, due.UnixMilli()))
}

// ARGV: call, token.
var finalCostEnd = redis.NewScript(`
if redis.call('HGET', KEYS[3], ARGV[1]) ~= ARGV[2] then return 0 end
redis.call('ZREM', KEYS[1], ARGV[1])
redis.call('HDEL', KEYS[2], ARGV[1])
redis.call('HDEL', KEYS[3], ARGV[1])
redis.call('HDEL', KEYS[5], ARGV[1])
if KEYS[7] then redis.call('HDEL', KEYS[7], ARGV[1]) return 1 end -- a mark: it is not counted
local org = string.match(ARGV[1], '^[^\n]*')
if redis.call('HINCRBY', KEYS[4], org, -1) <= 0 then redis.call('HDEL', KEYS[4], org) end
return 1
`)

// End implements finalcost.Store.
func (s *FinalCostStore) End(ctx context.Context, c *finalcost.Claim) error {
	return s.owned(s.eval(ctx, finalCostEnd, finalCostCall(c.Record), c.Token))
}

func (s *FinalCostStore) owned(n int64, err error) error {
	if err == nil && n == 0 {
		return finalcost.ErrLost
	}
	return err
}
