package budget

import (
	"context"
	"fmt"
	"sync"
	"time"

	"github.com/redis/go-redis/v9"
)

type holdEntry struct {
	amountUSD float64
	expiresAt time.Time
}

type SharedBudgetHoldStore struct {
	rdb   redis.Cmdable
	mu    sync.Mutex
	spent map[string]float64
	holds map[string]map[string]holdEntry
}

// acquireOrgHoldLua stores each hold as "<amount>:<expires_unix_ms>" and prunes
// expired holds on every acquire so crashed requests cannot eat budget forever.
var acquireOrgHoldLua = redis.NewScript(`
local spentKey = KEYS[1]
local holdsKey = KEYS[2]
local holdID = ARGV[1]
local amount = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local nowMs = tonumber(ARGV[4])
local expMs = tonumber(ARGV[5])

local spent = tonumber(redis.call('GET', spentKey) or '0')
local entries = redis.call('HGETALL', holdsKey)
local held = 0
for i = 1, #entries, 2 do
  local k = entries[i]
  local raw = entries[i + 1]
  local sep = string.find(raw, ':', 1, true)
  local val = 0
  local exp = 0
  if sep then
    val = tonumber(string.sub(raw, 1, sep - 1)) or 0
    exp = tonumber(string.sub(raw, sep + 1)) or 0
  else
    val = tonumber(raw) or 0
  end
  if exp > 0 and exp <= nowMs then
    redis.call('HDEL', holdsKey, k)
  elseif k ~= holdID then
    held = held + val
  end
end

if (spent + held + amount) > (limit + 1e-9) then
  return 0
end
redis.call('HSET', holdsKey, holdID, tostring(amount) .. ':' .. tostring(expMs))
return 1
`)

// releaseOrgHoldLua is atomic and idempotent: committedUSD is added to spentKey
// ONLY when HDEL actually removed an active hold (removed == 1), so retried
// releases never double-count spend.
var releaseOrgHoldLua = redis.NewScript(`
local spentKey = KEYS[1]
local holdsKey = KEYS[2]
local holdID = ARGV[1]
local committed = tonumber(ARGV[2])

local removed = redis.call('HDEL', holdsKey, holdID)
if removed == 1 and committed > 0 then
  redis.call('INCRBYFLOAT', spentKey, committed)
end
return removed
`)

func NewSharedBudgetHoldStore(rdb redis.Cmdable) *SharedBudgetHoldStore {
	return &SharedBudgetHoldStore{
		rdb:   rdb,
		spent: make(map[string]float64),
		holds: make(map[string]map[string]holdEntry),
	}
}

func (s *SharedBudgetHoldStore) AcquireHold(
	ctx context.Context,
	orgID, period, holdID string,
	amountUSD, limitUSD float64,
	ttl time.Duration,
) (bool, error) {
	if amountUSD <= 0 {
		return true, nil
	}
	if ttl <= 0 {
		ttl = 2 * time.Minute
	}
	scope := fmt.Sprintf("%s:%s", orgID, period)
	now := time.Now()
	exp := now.Add(ttl)
	if s.rdb != nil {
		ok, err := acquireOrgHoldLua.Run(
			ctx, s.rdb,
			[]string{"budget:spent:" + scope, "budget:holds:" + scope},
			holdID, amountUSD, limitUSD, now.UnixMilli(), exp.UnixMilli(),
		).Int()
		if err != nil {
			return false, err
		}
		return ok == 1, nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.holds[scope] == nil {
		s.holds[scope] = make(map[string]holdEntry)
	}
	var held float64
	for k, v := range s.holds[scope] {
		if !v.expiresAt.IsZero() && !v.expiresAt.After(now) {
			delete(s.holds[scope], k)
			continue
		}
		if k != holdID {
			held += v.amountUSD
		}
	}
	if s.spent[scope]+held+amountUSD > limitUSD+1e-9 {
		return false, nil
	}
	s.holds[scope][holdID] = holdEntry{amountUSD: amountUSD, expiresAt: exp}
	return true, nil
}

func (s *SharedBudgetHoldStore) ReleaseHold(ctx context.Context, orgID, period, holdID string, committedUSD float64) error {
	scope := fmt.Sprintf("%s:%s", orgID, period)
	if s.rdb != nil {
		_, err := releaseOrgHoldLua.Run(
			ctx, s.rdb,
			[]string{"budget:spent:" + scope, "budget:holds:" + scope},
			holdID, committedUSD,
		).Int()
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if m := s.holds[scope]; m != nil {
		if _, existed := m[holdID]; existed {
			delete(m, holdID)
			if committedUSD > 0 {
				s.spent[scope] += committedUSD
			}
		}
	}
	return nil
}

// GetSpent returns committed spend for a scope (useful for tests and diagnostics).
func (s *SharedBudgetHoldStore) GetSpent(ctx context.Context, orgID, period string) (float64, error) {
	scope := fmt.Sprintf("%s:%s", orgID, period)
	if s.rdb != nil {
		val, err := s.rdb.Get(ctx, "budget:spent:"+scope).Float64()
		if err == redis.Nil {
			return 0, nil
		}
		return val, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.spent[scope], nil
}
