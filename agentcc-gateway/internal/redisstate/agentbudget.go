package redisstate

import (
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/billing"
)

// AgentBudgetNoLimit is the limit of a call that sends no budget, and of a
// scope that has none.
const AgentBudgetNoLimit int64 = -1

// Statuses of a run-budget scope operation.
const (
	AgentBudgetOK        = "ok"
	AgentBudgetExhausted = "exhausted"
	AgentBudgetStopped   = "stopped"
)

// maxAgentBudgetScopeLen bounds a scope id (agent ids are at most 128 bytes).
const maxAgentBudgetScopeLen = 256

// ErrAgentBudgetUnavailable is every failure to reach the scope store.
var ErrAgentBudgetUnavailable = errors.New("redisstate: run budget store unavailable")

// errBadAgentBudgetKey refuses an org, scope or hold id that cannot be keyed.
var errBadAgentBudgetKey = errors.New("redisstate: run budget org, scope or hold id is empty or malformed")

// AgentBudgetState is a scope's counters after an operation, all in micros.
type AgentBudgetState struct {
	Status      string // one of the AgentBudget statuses ("" from Peek)
	LimitMicros int64  // AgentBudgetNoLimit when the scope has no limit
	SpentMicros int64
	HeldMicros  int64
	Stopped     bool
	StopReason  string // the stopped key's value
	Open        bool   // from Peek: no call was admitted under the limit yet, so a call can still change it
}

// HasLimit reports whether the scope has a limit.
func (s AgentBudgetState) HasLimit() bool { return s.LimitMicros >= 0 }

// RemainingMicros is what the scope can still hold: limit - spent - held,
// negative after an overshoot. Meaningful only with a limit.
func (s AgentBudgetState) RemainingMicros() int64 {
	return s.LimitMicros - s.SpentMicros - s.HeldMicros
}

// AgentBudgetStore is the per-run agent budget hot path in Redis:
// one scope's limit, spent and held counters, its holds and their expiries,
// and its stop marker, at abud:{<org>}:<scope>:limit|spent|held|holds|
// holdexp|stopped, every key sharing the org's hash tag. RESERVE, SETTLE and
// VOID are Lua scripts, so concurrent members of one run never hold more than
// the limit. Exported for callers outside the request pipeline, which pass
// their own hold id. Keys carry the prefix the store is made with: the
// gateway's redis.prefix on the release (cmd/agentcc/wiring_agentbudget.go;
// int's production keys have none), a per-test prefix in tests.
type AgentBudgetStore struct {
	client *Client
	prefix string
	now    func() time.Time
}

// NewAgentBudgetStore returns the store over client. A nil client is never
// available: every operation returns ErrAgentBudgetUnavailable.
func NewAgentBudgetStore(client *Client, prefix string) *AgentBudgetStore {
	return &AgentBudgetStore{client: client, prefix: prefix, now: time.Now}
}

// keys are the scope's keys, in the order every script takes them: limit,
// spent, held, holds, holdexp, stopped.
func (s *AgentBudgetStore) keys(org, scope string) []string {
	base := s.prefix + "abud:{" + org + "}:" + scope + ":"
	return []string{base + "limit", base + "spent", base + "held", base + "holds", base + "holdexp", base + "stopped"}
}

func validAgentBudgetKey(org, scope string) error {
	if validOrg(org) != nil || scope == "" || len(scope) > maxAgentBudgetScopeLen {
		return errBadAgentBudgetKey
	}
	for i := 0; i < len(scope); i++ {
		if c := scope[i]; c <= ' ' || c == '{' || c == '}' || c == 0x7f {
			return errBadAgentBudgetKey
		}
	}
	return nil
}

// run executes fn through the client's circuit breaker on its own timeout,
// so a hold is still released after the request's context has ended.
func (s *AgentBudgetStore) run(ctx context.Context, fn func(ctx context.Context, rdb redis.UniversalClient) error) error {
	if s.client == nil || !s.client.Available() {
		return ErrAgentBudgetUnavailable
	}
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), managedOpTimeout)
	defer cancel()
	if err := s.client.Do(func(rdb redis.UniversalClient) error { return fn(ctx, rdb) }); err != nil {
		return fmt.Errorf("%w: %v", ErrAgentBudgetUnavailable, err)
	}
	return nil
}

// script runs one of the scripts over the scope's keys.
func (s *AgentBudgetStore) script(ctx context.Context, sc *redis.Script, org, scope string, args ...any) (AgentBudgetState, error) {
	if err := validAgentBudgetKey(org, scope); err != nil {
		return AgentBudgetState{}, err
	}
	var reply []any
	err := s.run(ctx, func(ctx context.Context, rdb redis.UniversalClient) error {
		var err error
		reply, err = sc.Run(ctx, rdb, s.keys(org, scope), args...).Slice()
		return err
	})
	if err != nil {
		return AgentBudgetState{}, err
	}
	return parseAgentBudgetState(reply)
}

// Reserve holds micros on the scope under holdID until holdTTL, unless the
// scope is stopped or the hold does not fit in its limit. limitMicros is the
// caller's limit for the scope (AgentBudgetNoLimit for none): the first one
// sets it, a lower one lowers it, a higher one is ignored unless the limit is
// open (SetLimit). A hold id already held reuses its hold. Every key's TTL slides to scopeTTL.
func (s *AgentBudgetStore) Reserve(ctx context.Context, org, scope, holdID string, micros, limitMicros int64, holdTTL, scopeTTL time.Duration) (AgentBudgetState, error) {
	if holdID == "" {
		return AgentBudgetState{}, errBadAgentBudgetKey
	}
	now := s.now()
	return s.script(ctx, agentBudgetReserveScript, org, scope,
		holdID, max(micros, 0), now.Add(holdTTL).UnixMilli(), now.UnixMilli(), max(limitMicros, AgentBudgetNoLimit),
		ttlSeconds(scopeTTL), billing.SweepLimit)
}

// SetLimit keeps the limit that a call sends before anything can refuse the
// call, so that it holds for the scope's next calls too. The limit stays open
// until RESERVE admits a call: while it is, the next limit replaces it, higher
// or lower, and it ends after an hour (agentBudgetLua's keep). On a scope that
// has its limit (a strict one always has), and on a stopped one, it only reads.
func (s *AgentBudgetStore) SetLimit(ctx context.Context, org, scope string, limitMicros int64, scopeTTL time.Duration) (AgentBudgetState, error) {
	return s.script(ctx, agentBudgetSetLimitScript, org, scope, max(limitMicros, 0), ttlSeconds(scopeTTL))
}

// Extend lets holdID's hold live for holdTTL from now, when that is longer than it
// would. It checks no limit, adds nothing, and works on a stopped scope. It reports
// whether holdID still holds anything; a hold of a strict run is not here.
func (s *AgentBudgetStore) Extend(ctx context.Context, org, scope, holdID string, holdTTL, scopeTTL time.Duration) (held bool, err error) {
	if err := validAgentBudgetKey(org, scope); err != nil {
		return false, err
	}
	err = s.run(ctx, func(ctx context.Context, rdb redis.UniversalClient) error {
		var err error
		held, err = agentBudgetExtendScript.Run(ctx, rdb, s.keys(org, scope),
			holdID, s.now().Add(holdTTL).UnixMilli(), ttlSeconds(max(scopeTTL, holdTTL))).Bool()
		return err
	})
	return held, err
}

// Settle releases holdID's hold, if it is still held, and adds micros to
// spent: a call settles once, and what it cost is counted even when its hold
// is gone (another call of the same attempt released it, or it expired).
// Without an answer it sends micros a second time, which counts once. Not
// idempotent by hold id: the caller settles each call once.
func (s *AgentBudgetStore) Settle(ctx context.Context, org, scope, holdID string, micros int64, scopeTTL time.Duration) (AgentBudgetState, error) {
	return s.settleTwice(ctx, org, scope, holdID, micros, scopeTTL, rand.Text(), false)
}

// SettleLate is Settle for the call id, which waited for its cost: it counts once,
// whichever gateways settle it and however often.
func (s *AgentBudgetStore) SettleLate(ctx context.Context, id, org, scope, holdID string, micros int64, scopeTTL time.Duration) (AgentBudgetState, error) {
	return s.settleTwice(ctx, org, scope, holdID, micros, scopeTTL, id, true)
}

func (s *AgentBudgetStore) settleTwice(ctx context.Context, org, scope, holdID string, micros int64, scopeTTL time.Duration, id string, late bool) (AgentBudgetState, error) {
	st, err := s.settle(ctx, org, scope, holdID, max(micros, 0), scopeTTL, id, late)
	if err != nil {
		st, err = s.settle(ctx, org, scope, holdID, max(micros, 0), scopeTTL, id, late)
	}
	return st, err
}

// Void releases holdID's hold, if it is still held, and adds nothing.
func (s *AgentBudgetStore) Void(ctx context.Context, org, scope, holdID string, scopeTTL time.Duration) (AgentBudgetState, error) {
	return s.settle(ctx, org, scope, holdID, 0, scopeTTL, "", false)
}

// settle runs SETTLE as the booking id, or VOID, which adds nothing and has none.
func (s *AgentBudgetStore) settle(ctx context.Context, org, scope, holdID string, micros int64, scopeTTL time.Duration, id string, late bool) (AgentBudgetState, error) {
	if err := validAgentBudgetKey(org, scope); err != nil {
		return AgentBudgetState{}, err
	}
	var reply []any
	err := s.run(ctx, func(ctx context.Context, rdb redis.UniversalClient) error {
		keys := append(s.keys(org, scope), s.prefix+"abud:{"+org+"}:sent:"+id)
		var err error
		reply, err = agentBudgetSettleScript.Run(ctx, rdb, keys, holdID, micros, ttlSeconds(scopeTTL), s.client.markerLife(late)).Slice()
		return err
	})
	if err != nil {
		return AgentBudgetState{}, err
	}
	return parseAgentBudgetState(reply)
}

// Peek reads the scope's counters and stop marker without changing them.
func (s *AgentBudgetStore) Peek(ctx context.Context, org, scope string) (AgentBudgetState, error) {
	if err := validAgentBudgetKey(org, scope); err != nil {
		return AgentBudgetState{}, err
	}
	k := s.keys(org, scope)
	var vals []any
	err := s.run(ctx, func(ctx context.Context, rdb redis.UniversalClient) error {
		var err error
		vals, err = rdb.MGet(ctx, k[0], k[1], k[2], k[5], k[0]+":open").Result()
		return err
	})
	if err != nil {
		return AgentBudgetState{}, err
	}
	st := AgentBudgetState{LimitMicros: AgentBudgetNoLimit, SpentMicros: asInt(vals[1]), HeldMicros: asInt(vals[2])}
	if vals[0] != nil {
		st.LimitMicros = asInt(vals[0])
	} else if vals[4] != nil {
		st.LimitMicros, st.Open = asInt(vals[4]), true
	}
	if vals[3] != nil {
		st.Stopped = true
		st.StopReason, _ = vals[3].(string)
	}
	return st, nil
}

// Stop marks the scope stopped with reason for ttl: every later RESERVE on it
// is refused (the tool-call guard's run stop, guardrails.tool_calls.stop_run_on_block).
func (s *AgentBudgetStore) Stop(ctx context.Context, org, scope, reason string, ttl time.Duration) error {
	if err := validAgentBudgetKey(org, scope); err != nil {
		return err
	}
	key := s.keys(org, scope)[5]
	return s.run(ctx, func(ctx context.Context, rdb redis.UniversalClient) error {
		return rdb.Set(ctx, key, reason, time.Duration(ttlSeconds(ttl))*time.Second).Err()
	})
}

// ttlSeconds is d in whole seconds, at least 1.
func ttlSeconds(d time.Duration) int64 { return max(int64(d/time.Second), 1) }

// parseAgentBudgetState reads a script's reply: {status, limit, spent, held,
// stopped, reason}.
func parseAgentBudgetState(reply []any) (AgentBudgetState, error) {
	if len(reply) != 6 {
		return AgentBudgetState{}, fmt.Errorf("%w: unexpected script reply %v", ErrAgentBudgetUnavailable, reply)
	}
	status, _ := reply[0].(string)
	reason, _ := reply[5].(string)
	return AgentBudgetState{Status: status, LimitMicros: asInt(reply[1]), SpentMicros: asInt(reply[2]),
		HeldMicros: asInt(reply[3]), Stopped: asInt(reply[4]) == 1, StopReason: reason}, nil
}

// agentBudgetLua is what the scripts share. KEYS: limit, spent, held, holds,
// holdexp, stopped. state() is the reply every script ends with; release()
// drops one hold; slide() moves the TTL of the counters and holds (never the
// stop marker, whose TTL is its setter's). luaInt renders a Lua number as an
// integer string: tostring would write large values in exponent form.
// limit() is the scope's limit, or else the open one at <limit>:open: an amount
// under which no call was admitted yet. keep() writes that, for an hour at most.
const agentBudgetLua = `
local function luaInt(v) return string.format('%d', v) end
local function num(k) return tonumber(redis.call('GET', k) or '0') or 0 end
local function limit() return redis.call('GET', KEYS[1]) or redis.call('GET', KEYS[1]..':open') end
local function keep(amount, ttl) redis.call('SET', KEYS[1]..':open', amount, 'EX', math.min(tonumber(ttl), 3600)) end
local function state(status)
  local stopped, reason = 0, ''
  local stop = redis.call('GET', KEYS[6])
  if stop then stopped, reason = 1, stop end
  return {status, limit() or '-1', luaInt(num(KEYS[2])), luaInt(num(KEYS[3])), stopped, reason}
end
local function release(id)
  redis.call('ZREM', KEYS[5], id)
  local amt = tonumber(redis.call('HGET', KEYS[4], id) or '0') or 0
  if redis.call('HDEL', KEYS[4], id) == 0 then return end
  if amt > 0 and redis.call('DECRBY', KEYS[3], luaInt(amt)) < 0 then redis.call('SET', KEYS[3], '0') end
end
local function slide(ttl)
  for i = 1, 5 do redis.call('EXPIRE', KEYS[i], ttl) end
end
`

// agentBudgetSetLimitScript is SETLIMIT: ARGV[1] is the limit, ARGV[2] the scope
// TTL (s).
var agentBudgetSetLimitScript = redis.NewScript(agentBudgetLua + `
if redis.call('EXISTS', KEYS[6]) == 0 and redis.call('EXISTS', KEYS[1]) == 0 then keep(ARGV[1], ARGV[2]) end
return state('ok')
`)

// agentBudgetReserveScript is RESERVE: sweep up to ARGV[7] expired holds; a
// stopped scope refuses; apply the sent limit ARGV[5] (-1 for none), which
// replaces an open one also when it is higher; reuse a
// hold already held under ARGV[1], else hold ARGV[2] micros until ARGV[3]
// (ms) when it fits: refused when limit - spent <= 0 or limit - spent - held
// < micros. A hold of 0 is not recorded. ARGV[4] is now (ms), ARGV[6] the
// scope TTL (s). The limit is open until a call is admitted under it.
var agentBudgetReserveScript = redis.NewScript(agentBudgetLua + `
if redis.call('EXISTS',KEYS[1]..':strict')==1 then return redis.error_reply('strict run requires strict admission') end
for _, id in ipairs(redis.call('ZRANGEBYSCORE', KEYS[5], '-inf', ARGV[4], 'LIMIT', 0, tonumber(ARGV[7]))) do release(id) end
if redis.call('EXISTS', KEYS[6]) == 1 then
  slide(ARGV[6])
  return state('stopped')
end
local sent, cur, limit = tonumber(ARGV[5]), redis.call('GET', KEYS[1]), limit()
if sent >= 0 and (not cur or sent < tonumber(cur)) then
  limit = ARGV[5]
  if cur then redis.call('SET', KEYS[1], limit) end
end
local id, micros, status = ARGV[1], tonumber(ARGV[2]), 'ok'
if redis.call('HEXISTS', KEYS[4], id) == 1 then
  local exp = tonumber(redis.call('ZSCORE', KEYS[5], id) or '0') or 0
  if exp < tonumber(ARGV[3]) then redis.call('ZADD', KEYS[5], ARGV[3], id) end
else
  if limit then
    local left = tonumber(limit) - num(KEYS[2])
    if (left <= 0 and not (ARGV[8] == '1' and left == 0 and micros == 0)) or left - num(KEYS[3]) < micros then status = 'exhausted' end
  end
  if status == 'ok' and micros > 0 then
    redis.call('HSET', KEYS[4], id, ARGV[2])
    redis.call('ZADD', KEYS[5], ARGV[3], id)
    redis.call('INCRBY', KEYS[3], ARGV[2])
  end
end
if limit and not cur then
  if status == 'ok' then
    redis.call('SET', KEYS[1], limit)
    redis.call('DEL', KEYS[1]..':open')
  elseif sent >= 0 then keep(limit, ARGV[6]) end
end
slide(ARGV[6])
return state(status)
`)

// agentBudgetExtendScript is EXTEND: the hold of ARGV[1], if it is still held, lives
// until ARGV[2] (ms), and the scope's keys for ARGV[3] seconds. Nothing gets shorter. It
// replies 0 without a hold.
var agentBudgetExtendScript = redis.NewScript(agentBudgetLua + `
if redis.call('HEXISTS', KEYS[4], ARGV[1]) == 0 then return 0 end
if (tonumber(redis.call('ZSCORE', KEYS[5], ARGV[1]) or '0') or 0) < tonumber(ARGV[2]) then redis.call('ZADD', KEYS[5], ARGV[2], ARGV[1]) end
for i = 1, 5 do
  if redis.call('TTL', KEYS[i]) < tonumber(ARGV[3]) then redis.call('EXPIRE', KEYS[i], ARGV[3]) end
end
return 1
`)

// agentBudgetSettleScript is SETTLE and VOID: release the hold of ARGV[1] if
// it is still held, then add ARGV[2] micros to spent (0 for a void).
// ARGV[3] is the scope TTL (s). KEYS[7] is the marker of this booking, which stays for
// ARGV[4] seconds: with it there, nothing is added again.
var agentBudgetSettleScript = redis.NewScript(agentBudgetLua + `
if redis.call('EXISTS',KEYS[1]..':strict')==1 then return redis.error_reply('strict run requires replay-safe settlement') end
release(ARGV[1])
if tonumber(ARGV[2]) > 0 and redis.call('EXISTS', KEYS[7]) == 0 then
  redis.call('INCRBY', KEYS[2], ARGV[2])
  redis.call('SET', KEYS[7], '1', 'EX', ARGV[4])
end
slide(ARGV[3])
return state('ok')
`)
