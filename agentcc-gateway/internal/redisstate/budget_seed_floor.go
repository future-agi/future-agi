package redisstate

import (
	"context"
	"math"
	"time"

	"github.com/redis/go-redis/v9"
)

// SeedSpendFloorAt applies the floor to the caller's validated window.
func (s *BudgetStore) SeedSpendFloorAt(org, level, key, period string, at time.Time, total float64, models map[string]float64) bool {
	pinned := *s
	pinned.at = at
	return pinned.SeedSpendFloor(org, level, key, period, total, models)
}

// SeedSpendFloor never adds a second copy of spend already recorded directly
// (notably video settlement), nor lowers a live counter or removes receipts.
// Updating the total, model floors and TTL is atomic with reservations.
func (s *BudgetStore) SeedSpendFloor(org, level, key, period string, total float64, models map[string]float64) bool {
	// Do admits the recovery probe; checking Available here would claim it twice.
	if s.client == nil {
		return false
	}
	valid := func(n float64) bool {
		return n >= 0 && !math.IsNaN(n) && !math.IsInf(n, 0) && n < float64(math.MaxInt64)/microUnit
	}
	if !valid(total) {
		return false
	}
	args := []any{int64(budgetTTL(period) / time.Second), "total", usdToMicros(total)}
	for model, spend := range models {
		if !valid(spend) {
			return false
		}
		args = append(args, "model:"+model, usdToMicros(spend))
	}
	ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancel()
	return s.client.Do(func(c redis.UniversalClient) error {
		return seedSpendFloor.Run(ctx, c, []string{s.budgetKey(org, level, key, period)}, args...).Err()
	}) == nil
}

var seedSpendFloor = redis.NewScript(`
local typ=redis.call('TYPE',KEYS[1]).ok
if typ ~= 'none' and typ ~= 'hash' then return redis.error_reply('budget key type mismatch') end
for i=2,#ARGV,2 do
 local current=redis.call('HGET',KEYS[1],ARGV[i]) or '0'
 if current~='0' and not current:match('^%-?[1-9]%d*$') then return redis.error_reply('budget value invalid') end
end
for i=2,#ARGV,2 do
 local current=redis.call('HGET',KEYS[1],ARGV[i]) or '0'
 local floor=ARGV[i+1]
 -- HINCRBY stores canonical integers; Lua doubles lose adjacent micros above 2^53.
 if current:sub(1,1)=='-' or #floor>#current or (#floor==#current and floor>current) then
  redis.call('HSET',KEYS[1],ARGV[i],floor)
 end
end
if tonumber(ARGV[1])>0 and redis.call('TTL',KEYS[1])<0 then redis.call('EXPIRE',KEYS[1],ARGV[1]) end
return 1
`)
