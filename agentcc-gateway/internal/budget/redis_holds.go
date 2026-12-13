package budget

import (
	"context"
	"fmt"
	"sync"
	"time"

	"github.com/redis/go-redis/v9"
)

type SharedBudgetHoldStore struct {
	rdb   redis.Cmdable
	mu    sync.Mutex
	spent map[string]float64
	holds map[string]map[string]float64
}

var acquireOrgHoldLua = redis.NewScript(`
local spentKey = KEYS[1]
local holdsKey = KEYS[2]
local holdID = ARGV[1]
local amount = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local ttlSec = tonumber(ARGV[4])

local spent = tonumber(redis.call('GET', spentKey) or '0')
local vals = redis.call('HVALS', holdsKey)
local held = 0
for i = 1, #vals do
  held = held + (tonumber(vals[i]) or 0)
end
if (spent + held + amount) > limit then
  return 0
end
redis.call('HSET', holdsKey, holdID, tostring(amount))
redis.call('EXPIRE', holdsKey, ttlSec)
return 1
`)

func NewSharedBudgetHoldStore(rdb redis.Cmdable) *SharedBudgetHoldStore {
	return &SharedBudgetHoldStore{
		rdb:   rdb,
		spent: make(map[string]float64),
		holds: make(map[string]map[string]float64),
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
	scope := fmt.Sprintf("%s:%s", orgID, period)
	if s.rdb != nil {
		ttlSec := int64(ttl.Seconds())
		if ttlSec < 30 {
			ttlSec = 120
		}
		ok, err := acquireOrgHoldLua.Run(
			ctx, s.rdb,
			[]string{"budget:spent:" + scope, "budget:holds:" + scope},
			holdID, amountUSD, limitUSD, ttlSec,
		).Int()
		if err != nil {
			return false, err
		}
		return ok == 1, nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	var held float64
	for _, v := range s.holds[scope] {
		held += v
	}
	if s.spent[scope]+held+amountUSD > limitUSD+1e-9 {
		return false, nil
	}
	if s.holds[scope] == nil {
		s.holds[scope] = make(map[string]float64)
	}
	s.holds[scope][holdID] = amountUSD
	return true, nil
}

func (s *SharedBudgetHoldStore) ReleaseHold(ctx context.Context, orgID, period, holdID string, committedUSD float64) error {
	scope := fmt.Sprintf("%s:%s", orgID, period)
	if s.rdb != nil {
		pipe := s.rdb.Pipeline()
		pipe.HDel(ctx, "budget:holds:"+scope, holdID)
		if committedUSD > 0 {
			pipe.IncrByFloat(ctx, "budget:spent:"+scope, committedUSD)
		}
		_, err := pipe.Exec(ctx)
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if m := s.holds[scope]; m != nil {
		delete(m, holdID)
	}
	if committedUSD > 0 {
		s.spent[scope] += committedUSD
	}
	return nil
}
