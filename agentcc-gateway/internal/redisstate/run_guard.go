package redisstate

import (
	"context"
	"fmt"
	"strconv"
	"time"

	"github.com/redis/go-redis/v9"
)

// RunGuardState describes the stop marker shared by model and tool admission
// and the separate MCP envelope counter (including currently held calls).
type RunGuardState struct {
	Stopped    bool
	StopReason string
	Calls      int64
}

// RunGuard reads the run's stop marker and envelope count in one snapshot.
func (s *AgentBudgetStore) RunGuard(ctx context.Context, org, scope string) (RunGuardState, error) {
	return s.runGuard(ctx, org, scope, "read", "", 0)
}

// StopRun records an admin stop in the same marker as Stop, for the scope's
// TTL. The envelope count is unchanged. Retrying an identical stop does not
// extend its TTL. Calls already admitted are not cancelled.
func (s *AgentBudgetStore) StopRun(ctx context.Context, org, scope, reason string, ttl time.Duration) (RunGuardState, error) {
	return s.runGuard(ctx, org, scope, "stop", reason, ttl)
}

// ResumeRun atomically reopens the run and grants a fresh envelope allowance.
// It never clears model or tool budgets. Prior envelope holds stay in the
// replay history but become inert: their finalizers cannot alter the fresh
// count, even if a new call starts before an old one ends.
func (s *AgentBudgetStore) ResumeRun(ctx context.Context, org, scope string) (RunGuardState, error) {
	return s.runGuard(ctx, org, scope, "resume", "", 0)
}

// Every key shares the same Redis Cluster hash tag. Use a separate script
// from the hot path: ordinary reserve/settle still need only their own keys.
// KEYS: stop marker, envelope calls, envelope hold state.
//
// Resume keeps the hold format every toolReserve/toolFinish (current and
// older replicas alike) shares: an open hold is exactly 'held', and a finish
// acts only on 'held'. Rewriting each open hold to 'resumed' therefore makes
// any later finish of it a no-op on every replica, while HEXISTS still
// rejects its id as a replay. Per-tool counters and finished holds are
// untouched. Resume is a rare admin write; the hash holds one field per
// call in the run's TTL window.
var runGuardScript = redis.NewScript(`
if ARGV[1] == 'resume' then
  local state = redis.call('HGETALL', KEYS[3])
  for i = 1, #state, 2 do
    if state[i + 1] == 'held' then redis.call('HSET', KEYS[3], state[i], 'resumed') end
  end
  redis.call('DEL', KEYS[1], KEYS[2])
  return {false, '0'}
end
local stop = redis.call('GET', KEYS[1])
local calls = redis.call('GET', KEYS[2]) or '0'
if not string.match(calls, '^%d+$') then return redis.error_reply('invalid run envelope counter') end
if ARGV[1] == 'stop' and stop ~= ARGV[2] then
  redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
  stop = ARGV[2]
end
return {stop, calls}
`)

func (s *AgentBudgetStore) runGuard(ctx context.Context, org, scope, op, reason string, ttl time.Duration) (RunGuardState, error) {
	if err := validAgentBudgetKey(org, scope); err != nil {
		return RunGuardState{}, err
	}
	stop := s.keys(org, scope)[5]
	// Same key as EnvelopeRunGuard.count, not the tool budgets' mtb counter.
	calls := s.prefix + "mre:{" + org + "}:" + scope + ":calls"
	keys := []string{stop, calls, toolScopeKeys(calls)[2]}
	var reply []any
	err := s.run(ctx, func(ctx context.Context, rdb redis.UniversalClient) error {
		var err error
		reply, err = runGuardScript.Run(ctx, rdb, keys, op, reason, ttlSeconds(ttl)).Slice()
		return err
	})
	if err != nil {
		return RunGuardState{}, err
	}
	if len(reply) != 2 {
		return RunGuardState{}, fmt.Errorf("%w: invalid run guard response", ErrAgentBudgetUnavailable)
	}
	count, ok := reply[1].(string)
	if !ok {
		return RunGuardState{}, fmt.Errorf("%w: invalid run envelope count", ErrAgentBudgetUnavailable)
	}
	n, err := strconv.ParseInt(count, 10, 64)
	if err != nil || n < 0 {
		return RunGuardState{}, fmt.Errorf("%w: invalid run envelope count", ErrAgentBudgetUnavailable)
	}
	stopReason, stopped := reply[0].(string)
	return RunGuardState{Stopped: stopped, StopReason: stopReason, Calls: n}, nil
}
