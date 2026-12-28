package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/contracts/schematest"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// rgStates is a run-state store: stopped runs by org/scope, or an error.
type rgStates struct {
	mu      sync.Mutex
	stopped map[string]string // org/scope -> stop reason
	err     error
	reads   int
}

func (s *rgStates) Stopped(_ context.Context, org, scope string) (*models.APIError, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.reads++
	if s.err != nil {
		return nil, s.err
	}
	reason, ok := s.stopped[org+"/"+scope]
	if !ok {
		return nil, nil
	}
	return agentbudget.ErrRunStopped(scope, reason), nil
}

// rgCounter counts like the shared tool-call store: one counter per run key,
// holds by id, settle keeps the count and void gives it back.
type rgCounter struct {
	mu       sync.Mutex
	used     map[string]int64
	holds    map[string]string // hold -> "held", "settled" or "void"
	err      error
	reserves int
}

func newRGCounter() *rgCounter {
	return &rgCounter{used: map[string]int64{}, holds: map[string]string{}}
}

func (c *rgCounter) Reserve(_ context.Context, hold string, limits []redisstate.ToolCallLimit, _ time.Duration) (int, int64, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.reserves++
	if c.err != nil {
		return 0, 0, c.err
	}
	if _, dup := c.holds[hold]; dup {
		return -2, 0, nil
	}
	run := limits[0]
	if run.Limit >= 0 && c.used[run.Key] >= run.Limit {
		return 0, 0, nil
	}
	c.used[run.Key]++
	c.holds[hold] = "held"
	remaining := int64(-1)
	if run.Limit >= 0 {
		remaining = run.Limit - c.used[run.Key]
	}
	return -1, remaining, nil
}

func (c *rgCounter) Finish(_ context.Context, hold string, limits []redisstate.ToolCallLimit, executed bool, _ time.Duration) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.holds[hold] != "held" {
		return nil
	}
	if executed {
		c.holds[hold] = "settled"
		return nil
	}
	c.holds[hold] = "void"
	if c.used[limits[0].Key] > 0 {
		c.used[limits[0].Key]--
	}
	return nil
}

func (c *rgCounter) total() int64 {
	c.mu.Lock()
	defer c.mu.Unlock()
	var n int64
	for _, v := range c.used {
		n += v
	}
	return n
}

// rgOrg is an org config whose envelope is envelopes (JSON, "" for none)
// and whose budgets.fail_mode is failMode ("" for unset).
func rgOrg(t *testing.T, envelopes, failMode string) *tenant.OrgConfig {
	t.Helper()
	var cfg tenant.OrgConfig
	doc := map[string]any{}
	if envelopes != "" {
		doc["routing"] = map[string]any{"agents": map[string]any{"envelopes": json.RawMessage(envelopes)}}
	}
	if failMode != "" {
		doc["budgets"] = map[string]any{"enabled": false, "fail_mode": failMode}
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &cfg); err != nil {
		t.Fatal(err)
	}
	return &cfg
}

func rgCall(org *tenant.OrgConfig, run, toolCallID string) *CallContext {
	return &CallContext{
		RequestID:     "req-" + toolCallID,
		ToolCallID:    toolCallID,
		Principal:     Principal{Kind: PrincipalKey, KeyID: "key-1", OrgID: "org-1"},
		Agent:         models.AgentContext{RunID: run},
		OrgConfig:     org,
		VirtualServer: "vs-1",
		Upstream:      UpstreamRef{ServerID: "mock"},
		Tool:          ToolRef{ExposedName: "mock__echo", UpstreamName: "echo"},
		Args:          json.RawMessage(`{"v":1}`),
	}
}

func rgGuard(states RunStates, calls RunCallCounter) RunGuard {
	return NewRunGuard(RunGuardConfig{States: states, Calls: calls, KeyPrefix: "agentcc:"})
}

// rgContract fails the test unless d's error object is an mcp-denial-v1 Error.
func rgContract(t *testing.T, d *Denial) {
	t.Helper()
	raw, err := json.Marshal(d.Object())
	if err != nil {
		t.Fatal(err)
	}
	var obj map[string]any
	if err := json.Unmarshal(raw, &obj); err != nil {
		t.Fatal(err)
	}
	if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Error", obj); len(errs) > 0 {
		t.Fatalf("%s is not an mcp-denial-v1 Error: %v\n%s", d.Code, errs, raw)
	}
}

// rgFinish ends a call: executed or not, its finalizers run as the chain's do.
func rgFinish(cc *CallContext, executed bool) {
	cc.Executed, cc.Dispatched = executed, executed
	cc.runFinalizers()
}

func rgMeta(t *testing.T, d *Denial) map[string]any {
	t.Helper()
	raw, err := json.Marshal(d.Object().Metadata)
	if err != nil {
		t.Fatal(err)
	}
	meta := map[string]any{}
	if err := json.Unmarshal(raw, &meta); err != nil {
		t.Fatal(err)
	}
	return meta
}

func TestRunGuardRefusesAToolCallOfAStoppedRun(t *testing.T) {
	states := &rgStates{stopped: map[string]string{"org-1/run-1": "tool_call_blocked:mock__echo"}}
	calls := newRGCounter()
	g := rgGuard(states, calls)
	cc := rgCall(rgOrg(t, `{"defaults":{"max_calls":5}}`, ""), "run-1", "tc_1")
	d := g.Check(cc)
	if d == nil || d.Code != "agent_run_stopped" || d.Type != models.ErrTypePaymentRequired {
		t.Fatalf("stopped run: denial = %+v, want agent_run_stopped (%s)", d, models.ErrTypePaymentRequired)
	}
	if !d.InBand() {
		t.Fatal("a stopped run's refusal is answered in band, as every tools/call denial")
	}
	rgContract(t, d)
	meta := rgMeta(t, d)
	if meta["limit_source"] != models.LimitSourceRunStop || meta["reason"] != "tool_call_blocked:mock__echo" {
		t.Fatalf("stopped run metadata = %v, want the model path's run-stop object", meta)
	}
	if calls.reserves != 0 {
		t.Fatal("a stopped run's call was counted against its envelope")
	}
	// Another run of the same org is not stopped.
	if d := g.Check(rgCall(rgOrg(t, "", ""), "run-2", "tc_2")); d != nil {
		t.Fatalf("a run that is not stopped was refused: %+v", d)
	}
}

func TestRunGuardStopUsesBudgetScopeBeforeRunID(t *testing.T) {
	states := &rgStates{stopped: map[string]string{"org-1/ledger-9": "operator"}}
	g := rgGuard(states, newRGCounter())
	cc := rgCall(rgOrg(t, "", ""), "run-1", "tc_1")
	cc.Agent.BudgetScope = "ledger-9"
	if d := g.Check(cc); d == nil || d.Code != "agent_run_stopped" {
		t.Fatalf("budget scope ledger-9 is stopped: denial = %+v", d)
	}
}

func TestRunGuardStopByRunIDMatchesWhenBudgetScopeSet(t *testing.T) {
	states := &rgStates{stopped: map[string]string{"org-1/run-1": "stopped_by_admin"}}
	g := rgGuard(states, newRGCounter())
	cc := rgCall(rgOrg(t, "", ""), "run-1", "tc_1")
	cc.Agent.BudgetScope = "ledger-9"
	if d := g.Check(cc); d == nil || d.Code != "agent_run_stopped" {
		t.Fatalf("run-1 is stopped by RunID while BudgetScope=ledger-9 is set: denial = %+v", d)
	}
}

func TestRunGuardRefusesACallOverTheRunToolCallCap(t *testing.T) {
	calls := newRGCounter()
	g := rgGuard(&rgStates{}, calls)
	org := rgOrg(t, `{"defaults":{"max_calls":2}}`, "")
	for i := 1; i <= 2; i++ {
		cc := rgCall(org, "run-1", fmt.Sprintf("tc_%d", i))
		if d := g.Check(cc); d != nil {
			t.Fatalf("call %d of 2 refused: %+v", i, d)
		}
		rgFinish(cc, true)
	}
	cc := rgCall(org, "run-1", "tc_3")
	d := g.Check(cc)
	if d == nil || d.Code != CodeEnvelopeExceeded {
		t.Fatalf("third call over max_calls 2: denial = %+v, want %s", d, CodeEnvelopeExceeded)
	}
	rgContract(t, d)
	meta := rgMeta(t, d)
	if meta["scope"] != "run:run-1" || meta["dimension"] != "max_calls" || meta["limit_source"] != "agentcc_run_envelope" {
		t.Fatalf("over-cap metadata = %v", meta)
	}
	rgFinish(cc, false)
	if got := calls.total(); got != 2 {
		t.Fatalf("run counted %d calls, want 2 (a refused call is not counted)", got)
	}
	// A different run has its own count.
	if d := g.Check(rgCall(org, "run-2", "tc_4")); d != nil {
		t.Fatalf("another run's first call refused: %+v", d)
	}
}

func TestRunGuardDowngradeAndUnknownBreachActionsRefuseToolCalls(t *testing.T) {
	for _, action := range []string{"downgrade", "stop"} {
		g := rgGuard(&rgStates{}, newRGCounter())
		cc := rgCall(rgOrg(t, `{"defaults":{"max_calls":0},"on_breach":"`+action+`"}`, ""), "run-1", "tc_1")
		d := g.Check(cc)
		if d == nil || d.Code != CodeEnvelopeExceeded {
			t.Fatalf("on_breach %s: denial = %+v, want %s", action, d, CodeEnvelopeExceeded)
		}
		rgContract(t, d)
	}
}

func TestRunGuardVoidsTheCountOfACallThatNeverRan(t *testing.T) {
	calls := newRGCounter()
	g := rgGuard(&rgStates{}, calls)
	org := rgOrg(t, `{"defaults":{"max_calls":1}}`, "")
	first := rgCall(org, "run-1", "tc_1")
	if d := g.Check(first); d != nil {
		t.Fatal(d)
	}
	rgFinish(first, false) // refused by a later step: never dispatched
	second := rgCall(org, "run-1", "tc_2")
	if d := g.Check(second); d != nil {
		t.Fatalf("a call that never ran kept its count: %+v", d)
	}
	rgFinish(second, true)
	if d := g.Check(rgCall(org, "run-1", "tc_3")); d == nil || d.Code != CodeEnvelopeExceeded {
		t.Fatalf("an executed call must keep its count: denial = %+v", d)
	}
}

func TestRunGuardHoldsAToolCallWhenTheRunPolicyPauses(t *testing.T) {
	calls := newRGCounter()
	g := rgGuard(&rgStates{}, calls)
	org := rgOrg(t, `{"defaults":{"max_calls":1},"on_breach":"pause"}`, "")
	first := rgCall(org, "run-1", "tc_1")
	if d := g.Check(first); d != nil {
		t.Fatal(d)
	}
	rgFinish(first, true)

	held := rgCall(org, "run-1", "tc_2")
	d := g.Check(held)
	if d == nil || d.Code != CodeRunPaused {
		t.Fatalf("paused run over its cap: denial = %+v, want %s", d, CodeRunPaused)
	}
	rgContract(t, d)
	meta := rgMeta(t, d)
	if meta["dimension"] != "max_calls" || meta["limit"] != float64(1) {
		t.Fatalf("paused metadata = %v", meta)
	}
	if held.Executed || held.Dispatched || len(held.finalizers) != 0 {
		t.Fatal("a held call ran or holds a count")
	}
	if calls.total() != 1 {
		t.Fatalf("run counted %d calls, want 1 (a held call is not counted)", calls.total())
	}
}

// A paused run's refusal creates no approval, so mcp-denial-v1 does not
// require approve_url on agent_run_paused; it still allows one. An
// approval_required refusal does create one and must still carry its link.
func TestRunPausedRefusalIsAnMCPDenialWithOrWithoutApproveURL(t *testing.T) {
	g := rgGuard(&rgStates{}, newRGCounter())
	org := rgOrg(t, `{"defaults":{"max_calls":0},"on_breach":"pause"}`, "")
	d := g.Check(rgCall(org, "run-1", "tc_1"))
	if d == nil || d.Code != CodeRunPaused {
		t.Fatalf("paused run at a zero cap: denial = %+v, want %s", d, CodeRunPaused)
	}
	raw, err := json.Marshal(d.Object())
	if err != nil {
		t.Fatal(err)
	}
	errorObject := func(t *testing.T) map[string]any {
		t.Helper()
		var obj map[string]any
		if err := json.Unmarshal(raw, &obj); err != nil {
			t.Fatal(err)
		}
		return obj
	}

	without := errorObject(t)
	delete(without["metadata"].(map[string]any), "approve_url")
	if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Error", without); len(errs) > 0 {
		t.Fatalf("agent_run_paused without approve_url breaks mcp-denial-v1: %v", errs)
	}

	with := errorObject(t)
	// An earlier gateway sent this link; the schema still accepts it.
	with["metadata"].(map[string]any)["approve_url"] = "/dashboard/gateway/mcp?tab=approvals"
	if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Error", with); len(errs) > 0 {
		t.Fatalf("agent_run_paused with approve_url breaks mcp-denial-v1: %v", errs)
	}

	approval := map[string]any{
		"type":    "approval_required",
		"code":    "approval_required",
		"message": "This tool call needs an approval before it runs.",
		"param":   nil,
		"metadata": map[string]any{
			"approval_id": "apr_1",
			"status":      "pending",
			"approve_url": "https://app.example.com/dashboard/gateway/mcp?tab=approvals&id=apr_1",
			"poll_url":    "https://gateway.example.com/mcp/v/vs_1/approvals/apr_1",
			"expires_at":  "2026-10-16T09:25:12Z",
		},
	}
	if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Error", approval); len(errs) > 0 {
		t.Fatalf("approval_required with approve_url breaks mcp-denial-v1: %v", errs)
	}
	delete(approval["metadata"].(map[string]any), "approve_url")
	if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Error", approval); len(errs) == 0 {
		t.Fatal("approval_required without approve_url validates against mcp-denial-v1; it must not")
	}
}

// agent_run_paused creates no approval, so it carries no approval link: its
// metadata has no approve_url, at a cap of 0 and above it.
func TestRunGuardPausedRefusalHasNoApprovalLink(t *testing.T) {
	for _, max := range []int64{0, 1} {
		d := envelopeBreach("run-1", max, "pause", true)
		if d == nil || d.Code != CodeRunPaused {
			t.Fatalf("max_calls %d: denial = %+v, want %s", max, d, CodeRunPaused)
		}
		rgContract(t, d)
		meta := rgMeta(t, d)
		if v, ok := meta["approve_url"]; ok {
			t.Fatalf("max_calls %d: agent_run_paused carries approve_url %v, but it creates no approval", max, v)
		}
		if _, ok := meta["approval_id"]; ok {
			t.Fatalf("max_calls %d: agent_run_paused carries approval_id: %v", max, meta)
		}
	}
}

// The mcp-denial-v1 golden holds one agent_run_paused denial: the gateway's
// refusal at max_calls 1, with no approve_url, and a valid Denial.
func TestRunPausedGoldenHasNoApprovalLinkAndValidates(t *testing.T) {
	results, _ := schematest.ReadExample(t, "mcp-denial-v1.json")["results"].([]any)
	found := 0
	for _, r := range results {
		denial, _ := r.(map[string]any)
		meta, _ := denial["_meta"].(map[string]any)
		obj, _ := meta[MetaKeyError].(map[string]any)
		if obj["code"] != CodeRunPaused {
			continue
		}
		found++
		md, _ := obj["metadata"].(map[string]any)
		if _, ok := md["approve_url"]; ok {
			t.Fatalf("the golden agent_run_paused carries approve_url: %v", md)
		}
		if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Denial", denial); len(errs) > 0 {
			t.Fatalf("the golden agent_run_paused breaks mcp-denial-v1: %v", errs)
		}
		// The golden is what the gateway sends at max_calls 1.
		sent := envelopeBreach("run-1", 1, "pause", true)
		if obj["message"] != sent.Message || !reflect.DeepEqual(md, rgMeta(t, sent)) {
			t.Fatalf("the golden agent_run_paused is not the gateway's refusal:\n golden %v %v\n sent   %v %v", obj["message"], md, sent.Message, rgMeta(t, sent))
		}
	}
	if found != 1 {
		t.Fatalf("mcp-denial-v1.json has %d agent_run_paused denials, want 1", found)
	}
}

func TestRunGuardWarnServesAndCountsTheCallOverTheCap(t *testing.T) {
	calls := newRGCounter()
	g := rgGuard(&rgStates{}, calls)
	org := rgOrg(t, `{"defaults":{"max_calls":1},"on_breach":"warn"}`, "")
	for i := 1; i <= 3; i++ {
		cc := rgCall(org, "run-1", fmt.Sprintf("tc_%d", i))
		if d := g.Check(cc); d != nil {
			t.Fatalf("on_breach warn refused call %d: %+v", i, d)
		}
		if len(cc.ResponseMeta) != 0 {
			t.Fatalf("warned call carries _meta %v, which mcp-denial-v1 forbids on a later refusal", cc.ResponseMeta)
		}
		rgFinish(cc, true)
	}
	if calls.total() != 3 {
		t.Fatalf("run counted %d calls, want 3: a call served past the cap is counted", calls.total())
	}
	// A warned call that never ran gives its count back.
	cc := rgCall(org, "run-1", "tc_4")
	if d := g.Check(cc); d != nil {
		t.Fatal(d)
	}
	rgFinish(cc, false)
	if calls.total() != 3 {
		t.Fatalf("a warned call that never ran kept its count: %d", calls.total())
	}
}

func TestRunGuardLeavesCallsWithNoRunOrNoEnvelopeAsToday(t *testing.T) {
	states := &rgStates{stopped: map[string]string{}}
	calls := newRGCounter()
	g := rgGuard(states, calls)

	// No run id: no read, no count, no meta, no finalizer.
	noRun := rgCall(rgOrg(t, `{"defaults":{"max_calls":0}}`, ""), "", "tc_1")
	if d := g.Check(noRun); d != nil {
		t.Fatalf("a call with no run was refused: %+v", d)
	}
	if states.reads != 0 || calls.reserves != 0 || len(noRun.ResponseMeta) != 0 || len(noRun.finalizers) != 0 {
		t.Fatalf("a call with no run touched run state: reads %d reserves %d meta %v finalizers %d",
			states.reads, calls.reserves, noRun.ResponseMeta, len(noRun.finalizers))
	}

	// A run with no envelope (and none stopped): read once, never counted.
	for _, org := range []*tenant.OrgConfig{nil, rgOrg(t, "", ""), rgOrg(t, `{"on_breach":"stop"}`, "")} {
		cc := rgCall(org, "run-1", "tc_2")
		if d := g.Check(cc); d != nil {
			t.Fatalf("a run with no envelope was refused: %+v", d)
		}
		if len(cc.ResponseMeta) != 0 || len(cc.finalizers) != 0 {
			t.Fatalf("a run with no envelope got meta %v / %d finalizers", cc.ResponseMeta, len(cc.finalizers))
		}
	}
	if calls.reserves != 0 {
		t.Fatalf("a run with no envelope was counted (%d)", calls.reserves)
	}
}

func TestRunGuardWithNoRunStoreReadsNoStop(t *testing.T) {
	g := rgGuard(nil, newRGCounter())
	if d := g.Check(rgCall(rgOrg(t, "", ""), "run-1", "tc_1")); d != nil {
		t.Fatalf("with no run store (no Redis) a run with no envelope must be served as today: %+v", d)
	}
}

// The model path fails a run's state read closed unless the org sets
// budgets.fail_mode=open (server/messages_call_cap.go messagesRunCeiling,
// server/call_cap_gate.go capGateStoredRun, agentbudget Scopes.Reserve). So
// does the guard, with the MCP contract's policy_unavailable.
func TestRunGuardStateErrorFollowsTheModelPathFailMode(t *testing.T) {
	outage := errors.New("redis down")
	cases := []struct {
		name     string
		states   *rgStates
		calls    *rgCounter
		env      string
		failMode string
		want     string // "" for served
	}{
		{"stop read error, closed", &rgStates{err: outage}, newRGCounter(), "", "", CodePolicyUnavailable},
		{"stop read error, explicit closed", &rgStates{err: outage}, newRGCounter(), "", "closed", CodePolicyUnavailable},
		{"stop read error, open", &rgStates{err: outage}, newRGCounter(), "", "open", ""},
		{"count error, closed", &rgStates{}, &rgCounter{used: map[string]int64{}, holds: map[string]string{}, err: outage}, `{"defaults":{"max_calls":3}}`, "", CodePolicyUnavailable},
		{"count error, open", &rgStates{}, &rgCounter{used: map[string]int64{}, holds: map[string]string{}, err: outage}, `{"defaults":{"max_calls":3}}`, "open", ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			g := rgGuard(tc.states, tc.calls)
			cc := rgCall(rgOrg(t, tc.env, tc.failMode), "run-1", "tc_1")
			d := g.Check(cc)
			switch {
			case tc.want == "" && d != nil:
				t.Fatalf("fail_mode open must serve the call: %+v", d)
			case tc.want != "" && (d == nil || d.Code != tc.want || d.Type != models.ErrTypeServer):
				t.Fatalf("denial = %+v, want %s", d, tc.want)
			case d != nil:
				rgContract(t, d)
			}
		})
	}
}

func TestRunGuardWithNoCounterFailsAnEnvelopeClosed(t *testing.T) {
	g := rgGuard(&rgStates{}, nil)
	cc := rgCall(rgOrg(t, `{"defaults":{"max_calls":3}}`, ""), "run-1", "tc_1")
	if d := g.Check(cc); d == nil || d.Code != CodePolicyUnavailable {
		t.Fatalf("an envelope cap with no counter: denial = %+v, want policy_unavailable", d)
	}
}

func TestRunGuardAdmitsExactlyTheCapUnderConcurrency(t *testing.T) {
	calls := newRGCounter()
	g := rgGuard(&rgStates{}, calls)
	org := rgOrg(t, `{"defaults":{"max_calls":10}}`, "")
	var admitted, refused atomic.Int64
	var wg sync.WaitGroup
	for i := 0; i < 64; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			cc := rgCall(org, "run-1", fmt.Sprintf("tc_%d", i))
			if d := g.Check(cc); d != nil {
				if d.Code != CodeEnvelopeExceeded {
					t.Errorf("call %d: denial %+v", i, d)
				}
				refused.Add(1)
				rgFinish(cc, false)
				return
			}
			admitted.Add(1)
			rgFinish(cc, true)
		}(i)
	}
	wg.Wait()
	if admitted.Load() != 10 || refused.Load() != 54 {
		t.Fatalf("admitted %d refused %d, want 10 and 54", admitted.Load(), refused.Load())
	}
	if calls.total() != 10 {
		t.Fatalf("counted %d calls, want 10", calls.total())
	}
}

func TestRunGuardRunsAtTheBudgetStepBeforeAnyHold(t *testing.T) {
	s := &Server{}
	g := rgGuard(&rgStates{stopped: map[string]string{"org-1/run-1": "operator"}}, newRGCounter())
	held := &rgHolder{}
	s.SetDeps(Deps{RunGuard: g, RunBudget: held, ToolBudget: held})
	cc := rgCall(rgOrg(t, "", ""), "run-1", "tc_1")
	if d := reserveBudget(s, cc); d == nil || d.Code != "agent_run_stopped" {
		t.Fatalf("reserveBudget: denial = %+v, want agent_run_stopped", d)
	}
	if held.holds != 0 {
		t.Fatal("a stopped run's call took a budget hold")
	}
}

type rgHolder struct{ holds int }

func (h *rgHolder) Hold(*CallContext, int64) (BudgetHold, *Denial) {
	h.holds++
	return noHold{}, nil
}
