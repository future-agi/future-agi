package redisstate

import (
	"context"
	"testing"

	"github.com/redis/go-redis/v9"
)

// The F48 (0ecb42da) toolReserve and toolFinish scripts, copied verbatim
// (toolScopeExpiryLua included) as an "old replica" still running during a
// rolling upgrade. Do not edit them to match the current scripts: they pin
// the hold format ('held') that old and new replicas must keep sharing.
const f48ToolScopeExpiryLua = `
local function expireScope(ttl)
 local now=redis.call('TIME')
 local deadline=tonumber(now[1])*1000+math.floor(tonumber(now[2])/1000)+tonumber(ttl)*1000
 for _,key in ipairs(KEYS) do redis.call('PEXPIREAT',key,deadline) end
end
`

var f48ToolReserve = redis.NewScript(f48ToolScopeExpiryLua + `
expireScope(ARGV[2])
if redis.call('HEXISTS',KEYS[3],ARGV[1])==1 then return {-2,0} end
local used=tonumber(redis.call('GET',KEYS[1]) or '0')
local lim=tonumber(ARGV[3])
if lim>=0 and used>=lim then return {0,0} end
local remaining=-1
if lim>=0 then remaining=lim-used-1 end
for i=4,#ARGV,2 do
 used=tonumber(redis.call('HGET',KEYS[3],ARGV[i]) or '0')
 lim=tonumber(ARGV[i+1])
 if lim>=0 and used>=lim then return {(i-2)/2,0} end
 if lim>=0 and (remaining<0 or lim-used-1<remaining) then remaining=lim-used-1 end
end
redis.call('INCR',KEYS[1])
for i=4,#ARGV,2 do redis.call('HINCRBY',KEYS[3],ARGV[i],1) end
redis.call('HSET',KEYS[3],ARGV[1],'held')
expireScope(ARGV[2])
return {-1,remaining}
`)

var f48ToolFinish = redis.NewScript(f48ToolScopeExpiryLua + `
if redis.call('HGET',KEYS[3],ARGV[1])~='held' then return 0 end
if ARGV[2]=='void' then
 if tonumber(redis.call('GET',KEYS[1]) or '0')>0 then redis.call('DECR',KEYS[1]) end
 for i=4,#ARGV do
  if tonumber(redis.call('HGET',KEYS[3],ARGV[i]) or '0')>0 then
   redis.call('HINCRBY',KEYS[3],ARGV[i],-1)
  end
 end
end
redis.call('HSET',KEYS[3],ARGV[1],ARGV[2])
expireScope(ARGV[3])
return 1
`)

// rollingRun drives one run's envelope counter from an old (F48) and a new
// replica at once, with the admin resume in between.
type rollingRun struct {
	t      *testing.T
	guard  *AgentBudgetStore
	calls  *ToolCallBudgetStore
	rdb    redis.UniversalClient
	run    string
	limits []ToolCallLimit
}

func newRollingRun(t *testing.T, max int64) *rollingRun {
	store, rdb, prefix := agentBudgetTestStore(t)
	run := prefix + "mre:{" + abOrg + "}:" + abScope + ":calls"
	return &rollingRun{t: t, guard: store, calls: NewToolCallBudgetStore(store.client), rdb: rdb, run: run,
		limits: []ToolCallLimit{{Key: run, Limit: max}}}
}

func (r *rollingRun) hold(id string) string { return r.run + ":hold:" + id }

func (r *rollingRun) newReserve(id string) int {
	r.t.Helper()
	index, _, err := r.calls.Reserve(context.Background(), r.hold(id), r.limits, abTTL)
	if err != nil {
		r.t.Fatalf("new reserve %s: %v", id, err)
	}
	return index
}

func (r *rollingRun) newFinish(id string, executed bool) {
	r.t.Helper()
	if err := r.calls.Finish(context.Background(), r.hold(id), r.limits, executed, abTTL); err != nil {
		r.t.Fatalf("new finish %s: %v", id, err)
	}
}

func (r *rollingRun) oldReserve(id string) int {
	r.t.Helper()
	v, err := f48ToolReserve.Run(context.Background(), r.rdb, toolScopeKeys(r.run), r.hold(id), ttlSeconds(abTTL), r.limits[0].Limit).Int64Slice()
	if err != nil {
		r.t.Fatalf("old reserve %s: %v", id, err)
	}
	return int(v[0])
}

func (r *rollingRun) oldFinish(id string, executed bool) {
	r.t.Helper()
	state := "void"
	if executed {
		state = "settled"
	}
	if err := f48ToolFinish.Run(context.Background(), r.rdb, toolScopeKeys(r.run), r.hold(id), state, ttlSeconds(abTTL)).Err(); err != nil {
		r.t.Fatalf("old finish %s: %v", id, err)
	}
}

func (r *rollingRun) resume() {
	r.t.Helper()
	if _, err := r.guard.ResumeRun(context.Background(), abOrg, abScope); err != nil {
		r.t.Fatalf("resume: %v", err)
	}
}

func (r *rollingRun) wantCalls(want int64, why string) {
	r.t.Helper()
	st, err := r.guard.RunGuard(context.Background(), abOrg, abScope)
	if err != nil {
		r.t.Fatalf("read run guard: %v", err)
	}
	if st.Calls != want {
		r.t.Fatalf("%s: run counts %d calls, want %d", why, st.Calls, want)
	}
}

func TestRunGuardResumeOldReplicaHoldBeforeResumeVoidedAfterLeavesFreshCount(t *testing.T) {
	r := newRollingRun(t, 5)
	if r.oldReserve("a") != -1 {
		t.Fatal("old replica refused the first call")
	}
	r.resume()
	if r.newReserve("b") != -1 {
		t.Fatal("new replica refused the first call after resume")
	}
	r.oldFinish("a", false)
	r.wantCalls(1, "old replica voided a call held before resume")
	r.newFinish("a", false)
	r.wantCalls(1, "new replica voided a call held before resume")
}

func TestRunGuardResumeOldReplicaHoldBeforeResumeSettledAfterLeavesFreshCount(t *testing.T) {
	r := newRollingRun(t, 5)
	r.oldReserve("a")
	r.resume()
	r.newReserve("b")
	r.oldFinish("a", true)
	r.wantCalls(1, "old replica settled a call held before resume")
}

func TestRunGuardResumeHoldsTakenAfterResumeFinishOnEitherReplica(t *testing.T) {
	r := newRollingRun(t, 5)
	r.oldReserve("pre")
	r.resume()
	if r.oldReserve("a") != -1 {
		t.Fatal("old replica refused a call after resume")
	}
	r.wantCalls(1, "old replica counted a call after resume")
	r.oldFinish("a", false)
	r.wantCalls(0, "old replica voided its own call after resume")

	r.oldReserve("b")
	r.newFinish("b", false)
	r.wantCalls(0, "new replica voided an old replica's call after resume")

	r.newReserve("c")
	r.oldFinish("c", false)
	r.wantCalls(0, "old replica voided a new replica's call after resume")
}

func TestRunGuardResumeNewHoldBeforeResumeHasNoEffectAfter(t *testing.T) {
	r := newRollingRun(t, 5)
	r.newReserve("a")
	r.newReserve("a2")
	r.resume()
	r.wantCalls(0, "resume")
	r.newReserve("b")
	r.newFinish("a", false)
	r.wantCalls(1, "new replica voided a call held before resume")
	r.oldFinish("a2", false)
	r.wantCalls(1, "old replica voided a new call held before resume")
}

func TestRunGuardResumeStillRejectsReplayOfAHoldFromBeforeResume(t *testing.T) {
	r := newRollingRun(t, 5)
	r.newReserve("a")
	r.oldReserve("b")
	r.newFinish("b", true)
	r.resume()
	for _, id := range []string{"a", "b"} {
		if got := r.newReserve(id); got != -2 {
			t.Fatalf("new replica reserve of pre-resume hold %s = %d, want -2 (replay)", id, got)
		}
		if got := r.oldReserve(id); got != -2 {
			t.Fatalf("old replica reserve of pre-resume hold %s = %d, want -2 (replay)", id, got)
		}
	}
	r.wantCalls(0, "replays after resume")
}

func TestRunGuardResumeMixedReplicasCountAgainstMaxCalls(t *testing.T) {
	r := newRollingRun(t, 2)
	r.oldReserve("p1")
	r.newReserve("p2")
	if r.newReserve("p3") != 0 {
		t.Fatal("third call before resume was admitted past max_calls 2")
	}
	r.resume()
	if r.oldReserve("a") != -1 || r.newReserve("b") != -1 {
		t.Fatal("a call within max_calls was refused after resume")
	}
	if r.oldReserve("c") != 0 || r.newReserve("d") != 0 {
		t.Fatal("a third call after resume was admitted past max_calls 2")
	}
	r.oldFinish("p1", false)
	r.newFinish("p2", false)
	if r.newReserve("e") != 0 {
		t.Fatal("finishing pre-resume holds opened room after resume")
	}
	r.newFinish("a", false)
	if r.oldReserve("f") != -1 {
		t.Fatal("voiding a post-resume call did not open room for one more")
	}
	if r.newReserve("g") != 0 {
		t.Fatal("admitted past max_calls 2 after a void")
	}
	r.wantCalls(2, "mixed replicas after resume")
}

func TestRunGuardResumeLeavesPerToolFieldsAndNoEpochField(t *testing.T) {
	r := newRollingRun(t, 5)
	tool := r.run + ":tool:x"
	if _, _, err := r.calls.Reserve(context.Background(), r.hold("a"), append(r.limits, ToolCallLimit{Key: tool, Limit: 9}), abTTL); err != nil {
		t.Fatal(err)
	}
	r.resume()
	state := r.rdb.HGetAll(context.Background(), toolScopeKeys(r.run)[2]).Val()
	if state[tool] != "1" {
		t.Fatalf("per-tool field = %q after resume, want 1 unchanged", state[tool])
	}
	if v := state[r.hold("a")]; v == "" || v == "held" {
		t.Fatalf("pre-resume hold is %q after resume, want an inert value", v)
	}
	if len(state) != 2 {
		t.Fatalf("state hash after resume = %v, want only the tool field and the hold", state)
	}
}
