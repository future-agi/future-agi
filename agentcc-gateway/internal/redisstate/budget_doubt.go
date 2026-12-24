package redisstate

import (
	"context"
	"math"
	"strconv"
	"time"

	"github.com/redis/go-redis/v9"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
)

// Request logs in doubt are those that wait although the control plane may have them
// (logspool.Batch.Unsure). A seed puts them into a shared counter too, or a gateway
// would let through what another one counts. What turns out to count twice is taken
// away again.
//
// A note beside the counter, in <counter>:doubt, holds for each of its numbers how
// much such seeds have added ("in:") and how much of that is taken away ("out:"), and
// the seeds that can settle it ("seed:"). The first one that is settled ends it: all
// of them know the same logs. So several gateways take an amount away once, and a gateway
// that starts takes over from one that was killed.

// doubtNoteTTL bounds a note whose seeds are never settled.
const doubtNoteTTL = 35 * 24 * time.Hour

// SeedDoubt raises a counter to all, which has the logs in doubt, and sure is without
// them. A counter that in leaves alone gets sure as a floor, but with
// budget.DoubtInNew nothing. seed is the number that LowerDoubt settles it with; no two are the same.
func (s *BudgetStore) SeedDoubt(org, level, key, period string, at time.Time, in budgetpkg.DoubtIn, seed uint64, sure, all budgetpkg.Spend) bool {
	args := []any{int64(budgetTTL(period) / time.Second), int64(doubtNoteTTL / time.Second), string(in), strconv.FormatUint(seed, 10)}
	add := func(field string, sure, all float64) bool {
		args = append(args, field, usdToMicros(sure), usdToMicros(max(sure, all)))
		return validSpend(sure) && validSpend(all)
	}
	ok := add("total", sure.Total, all.Total)
	for model, spend := range all.Models {
		ok = add("model:"+model, sure.Models[model], spend) && ok
	}
	return ok && s.runDoubt(seedDoubtScript, s.budgetKeyAt(org, level, key, period, at), args)
}

// LowerDoubt takes from a counter what is known to count twice of that seed: not what
// was taken before, and never more than the logs in doubt had added. last says that
// it is all there is. It does nothing when another seed has settled the counter.
func (s *BudgetStore) LowerDoubt(org, level, key, period string, at time.Time, seed uint64, twice budgetpkg.Spend, last bool) bool {
	args := []any{strconv.FormatUint(seed, 10), flagArg(last), "total", usdToMicros(twice.Total)}
	ok := validSpend(twice.Total)
	for model, spend := range twice.Models {
		args = append(args, "model:"+model, usdToMicros(spend))
		ok = ok && validSpend(spend)
	}
	return ok && s.runDoubt(lowerDoubtScript, s.budgetKeyAt(org, level, key, period, at), args)
}

func (s *BudgetStore) runDoubt(script *redis.Script, counter string, args []any) bool {
	if s.client == nil || !s.client.Available() {
		return false
	}
	ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancel()
	return s.client.Do(func(c redis.UniversalClient) error {
		return script.Run(ctx, c, []string{counter, counter + ":doubt"}, args...).Err()
	}) == nil
}

func (s *BudgetStore) budgetKeyAt(org, level, key, period string, at time.Time) string {
	pinned := *s
	pinned.at = at
	return pinned.budgetKey(org, level, key, period)
}

// validSpend reports whether a counter can hold n.
func validSpend(n float64) bool {
	return n >= 0 && !math.IsNaN(n) && !math.IsInf(n, 0) && n < float64(math.MaxInt64)/microUnit
}

func flagArg(b bool) string {
	if b {
		return "1"
	}
	return "0"
}

// KEYS: the counter, its note. ARGV: ttl of the counter, ttl of the note, budget.DoubtIn,
// seed, then for each number: field, sure, all.
var seedDoubtScript = redis.NewScript(`
local counter, note = KEYS[1], KEYS[2]
local typ = redis.call('TYPE', counter).ok
if typ ~= 'none' and typ ~= 'hash' then return redis.error_reply('budget key type mismatch') end
if typ == 'none' then redis.call('DEL', note) end
if typ == 'none' or ARGV[3] ~= 'new' then
  for i = 5, #ARGV, 3 do
    local field, sure, all = ARGV[i], tonumber(ARGV[i+1]), tonumber(ARGV[i+2])
    local now = tonumber(redis.call('HGET', counter, field) or '0')
    local without = math.max(now, sure)
    if all > without and (ARGV[3] ~= 'behind' or now <= sure) then
      redis.call('HSET', counter, field, ARGV[i+2])
      redis.call('HINCRBY', note, 'in:' .. field, string.format('%.0f', all - without))
    elseif sure > now or typ == 'none' then
      redis.call('HSET', counter, field, ARGV[i+1])
    end
  end
  if tonumber(ARGV[1]) > 0 and redis.call('TTL', counter) < 0 then redis.call('EXPIRE', counter, ARGV[1]) end
end
if redis.call('EXISTS', note) == 1 then
  redis.call('HSET', note, 'seed:' .. ARGV[4], '1')
  redis.call('EXPIRE', note, ARGV[2])
end
return 1
`)

// KEYS: the counter, its note. ARGV: seed, last, then for each number: field, twice.
var lowerDoubtScript = redis.NewScript(`
local counter, note = KEYS[1], KEYS[2]
if redis.call('HEXISTS', note, 'seed:' .. ARGV[1]) == 0 then return 0 end
if redis.call('EXISTS', counter) == 1 then
  for i = 3, #ARGV, 2 do
    local field = ARGV[i]
    local added = tonumber(redis.call('HGET', note, 'in:' .. field) or '0')
    local taken = tonumber(redis.call('HGET', note, 'out:' .. field) or '0')
    local take = math.min(tonumber(ARGV[i+1]), added) - taken
    if take > 0 then
      redis.call('HINCRBY', counter, field, string.format('%.0f', -take))
      redis.call('HINCRBY', note, 'out:' .. field, string.format('%.0f', take))
    end
  end
end
if ARGV[2] == '1' then redis.call('DEL', note) end
return 1
`)
