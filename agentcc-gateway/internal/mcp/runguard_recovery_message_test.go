package mcp

import (
	"context"
	"os"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/oklog/ulid/v2"
)

// The run guard's refusals name only recovery paths that exist: approving
// requests in Gateway > MCP tools > Approvals does not release a paused run,
// and the Console has the limit in Gateway > Settings > Run guard. What does exist: an
// Owner or Admin resuming the run (Connectors & MCP > Analytics & tool calls > Call log, or POST
// /agentcc/mcp/runs/<scope>/resume/), starting a new run (a new run id, and
// a new budget scope when one is set), and an Owner or Admin raising
// routing.agents.envelopes.defaults.max_calls in Gateway > Settings > Run
// guard (or through the org-config API),
// after which the same run's next call is admitted.

// promisesNoMissingPath fails when msg promises a recovery that does not
// exist, or still carries the earlier wording.
func promisesNoMissingPath(t *testing.T, code, msg string) {
	t.Helper()
	for _, gone := range []string{
		"A person must let the run continue",
		"ask an administrator",
		"resume button",
		"Resume the run",
		"until someone approves",
		"approve the pending",
		"Nothing is waiting for approval",
		"are then admitted",
		"the Console has no field",
	} {
		if strings.Contains(msg, gone) {
			t.Errorf("%s message = %q, still says %q", code, msg, gone)
		}
	}
}

func requireFragments(t *testing.T, code, msg string, want ...string) {
	t.Helper()
	for _, w := range want {
		if !strings.Contains(msg, w) {
			t.Errorf("%s message = %q, missing %q", code, msg, w)
		}
	}
}

// A new run only helps in a new run scope: the guard keys a run by its
// budget scope before its run id, and a runtime token pins the scope.
const newRunFragment = "To go on, start a new run in a new run scope: a new x-agentcc-budget-scope if the run sends one, else a new x-agentcc-run-id (a runtime token pins the scope, so it needs a new token with a new budget_scope)."

// Raising max_calls admits later calls only once the gateway applies a limit
// above the run's counted calls.
const raiseFragment = "Or ask an Owner or Admin to raise max_calls in Gateway > Settings > Run guard in the Console (or through the org-config API); once the gateway applies a limit above the calls this run has counted, this run's later calls can be admitted again."

// overCap drives a run past a max_calls 1 envelope with onBreach and returns
// the refusal of its second call.
func overCap(t *testing.T, onBreach string) *Denial {
	t.Helper()
	g := rgGuard(&rgStates{}, newRGCounter())
	env := `{"defaults":{"max_calls":1}}`
	if onBreach != "" {
		env = `{"defaults":{"max_calls":1},"on_breach":"` + onBreach + `"}`
	}
	org := rgOrg(t, env, "")
	first := rgCall(org, "run-1", "tc_1")
	if d := g.Check(first); d != nil {
		t.Fatal(d)
	}
	rgFinish(first, true)
	d := g.Check(rgCall(org, "run-1", "tc_2"))
	if d == nil {
		t.Fatal("second call over max_calls 1 was admitted")
	}
	rgContract(t, d)
	return d
}

func TestRunPausedMessageNamesOnlyRealRecoveryPaths(t *testing.T) {
	d := overCap(t, "pause")
	if d.Code != CodeRunPaused {
		t.Fatalf("denial code = %s, want %s", d.Code, CodeRunPaused)
	}
	promisesNoMissingPath(t, d.Code, d.Message)
	requireFragments(t, d.Code, d.Message,
		"This run is paused: it has reached its tool-call limit (routing.agents.envelopes.defaults.max_calls = 1).",
		"No tool call was sent.",
		"This refusal did not create an approval, and the Approvals page cannot release the run.",
		"An Owner or Admin can resume this run, with a fresh tool-call allowance, in Connectors & MCP > Analytics & tool calls > Call log, or with POST /agentcc/mcp/runs/run-1/resume/.",
		newRunFragment,
		raiseFragment,
	)
	if strings.Contains(d.Message, "has made the") {
		t.Errorf("%s message = %q, claims an exact count of calls made", d.Code, d.Message)
	}
}

// A gateway without a run store (no Redis) cannot resume a run, so its refusal
// does not offer that; the other ways past the limit stay.
func TestRunPausedMessageWithoutARunStoreOffersNoResume(t *testing.T) {
	g := rgGuard(nil, newRGCounter())
	org := rgOrg(t, `{"defaults":{"max_calls":1},"on_breach":"pause"}`, "")
	if d := g.Check(rgCall(org, "run-1", "tc_1")); d != nil {
		t.Fatal(d)
	}
	d := g.Check(rgCall(org, "run-1", "tc_2"))
	if d == nil || d.Code != CodeRunPaused {
		t.Fatalf("second call = %+v, want %s", d, CodeRunPaused)
	}
	rgContract(t, d)
	if strings.Contains(strings.ToLower(d.Message), "resume") {
		t.Errorf("message = %q, offers a resume that this gateway cannot do", d.Message)
	}
	requireFragments(t, d.Code, d.Message, "This run is paused", newRunFragment, raiseFragment)
}

func TestEnvelopeExceededMessageNamesOnlyRealRecoveryPaths(t *testing.T) {
	for _, action := range []string{"", "stop", "downgrade"} {
		t.Run("on_breach="+action, func(t *testing.T) {
			d := overCap(t, action)
			if d.Code != CodeEnvelopeExceeded {
				t.Fatalf("denial code = %s, want %s", d.Code, CodeEnvelopeExceeded)
			}
			promisesNoMissingPath(t, d.Code, d.Message)
			if rgMeta(t, d)["remedy_hint"] != "start_new_run" {
				t.Errorf("%s metadata = %v, want remedy_hint start_new_run above a zero limit", d.Code, rgMeta(t, d))
			}
			requireFragments(t, d.Code, d.Message,
				"This run has reached its tool-call limit (routing.agents.envelopes.defaults.max_calls = 1).",
				"No tool call was sent.",
				newRunFragment,
				raiseFragment,
			)
		})
	}
}

// The message's promise holds: after max_calls is raised, the same run's
// next call is admitted without a new run.
func TestRaisedMaxCallsAdmitsTheSameRun(t *testing.T) {
	calls := newRGCounter()
	g := rgGuard(&rgStates{}, calls)
	org := rgOrg(t, `{"defaults":{"max_calls":1},"on_breach":"pause"}`, "")
	first := rgCall(org, "run-1", "tc_1")
	if d := g.Check(first); d != nil {
		t.Fatal(d)
	}
	rgFinish(first, true)
	if d := g.Check(rgCall(org, "run-1", "tc_2")); d == nil || d.Code != CodeRunPaused {
		t.Fatalf("over the cap: denial = %+v, want %s", d, CodeRunPaused)
	}
	raised := rgOrg(t, `{"defaults":{"max_calls":2},"on_breach":"pause"}`, "")
	if d := g.Check(rgCall(raised, "run-1", "tc_3")); d != nil {
		t.Fatalf("same run after max_calls was raised to 2: denial = %+v, want admitted", d)
	}
}

func TestRunStoppedMessageNamesOnlyRealRecoveryPaths(t *testing.T) {
	d := DenialFromAPIError(agentbudget.ErrRunStopped("run-1", "operator_stop"))
	d.Layer = denialLayerRunGuard
	rgContract(t, d)
	promisesNoMissingPath(t, d.Code, d.Message)
	requireFragments(t, d.Code, d.Message,
		"This run was stopped (operator_stop).",
		"An Owner or Admin can resume it in AI Gateway > Runs, in Connectors & MCP > Analytics & tool calls > Call log, or with POST /agentcc/mcp/runs/run-1/resume/.",
		"Or start a new run in a new run scope: a new x-agentcc-budget-scope if the run sends one, else a new x-agentcc-run-id (a runtime token pins the scope, so it needs a new token with a new budget_scope).",
	)
}

// The same promise on the shared store (Redis Lua): the counter keeps no
// ceiling, so a raised max_calls admits the paused run's next call.
func TestRaisedMaxCallsAdmitsTheSameRunOnSharedRedis(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR required for the shared run counter")
	}
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, DB: 13})
	if err != nil {
		t.Fatal(err)
	}
	org := "rg-" + ulid.Make().String()
	t.Cleanup(func() {
		keys, err := client.Redis().Keys(context.Background(), "agentcc:mre:{"+org+"}:*").Result()
		if err == nil && len(keys) > 0 {
			client.Redis().Del(context.Background(), keys...)
		}
		client.Close()
	})
	g := rgGuard(&rgStates{}, redisstate.NewToolCallBudgetStore(client))
	call := func(cfg string, id string) *CallContext {
		cc := rgCall(rgOrg(t, cfg, ""), "run-raised", id)
		cc.Principal.OrgID = org
		return cc
	}
	first := call(`{"defaults":{"max_calls":1},"on_breach":"pause"}`, "tc_1")
	if d := g.Check(first); d != nil {
		t.Fatal(d)
	}
	rgFinish(first, true)
	if d := g.Check(call(`{"defaults":{"max_calls":1},"on_breach":"pause"}`, "tc_2")); d == nil || d.Code != CodeRunPaused {
		t.Fatalf("over the cap: denial = %+v, want %s", d, CodeRunPaused)
	}
	if d := g.Check(call(`{"defaults":{"max_calls":2},"on_breach":"pause"}`, "tc_3")); d != nil {
		t.Fatalf("same run after max_calls was raised to 2: denial = %+v, want admitted", d)
	}
}

// At max_calls 0 a new run is refused too, so the message does not offer it.
func TestZeroMaxCallsMessageOffersNoNewRun(t *testing.T) {
	for _, action := range []string{"pause", "stop"} {
		t.Run("on_breach="+action, func(t *testing.T) {
			g := rgGuard(&rgStates{}, newRGCounter())
			org := rgOrg(t, `{"defaults":{"max_calls":0},"on_breach":"`+action+`"}`, "")
			d := g.Check(rgCall(org, "run-fresh", "tc_1"))
			if d == nil {
				t.Fatal("first call of a fresh run under max_calls 0 was admitted")
			}
			rgContract(t, d)
			promisesNoMissingPath(t, d.Code, d.Message)
			if strings.Contains(d.Message, "start a new run") {
				t.Errorf("%s message = %q, offers a new run that max_calls 0 also refuses", d.Code, d.Message)
			}
			if hint, ok := rgMeta(t, d)["remedy_hint"]; ok {
				t.Errorf("%s remedy_hint = %v at max_calls 0, where a new run is refused too", d.Code, hint)
			}
			requireFragments(t, d.Code, d.Message,
				"(routing.agents.envelopes.defaults.max_calls = 0)",
				"A new run is refused too while the limit is 0.",
				"To go on, ask an Owner or Admin to raise max_calls in Gateway > Settings > Run guard in the Console (or through the org-config API); once the gateway applies a limit above the calls this run has counted, this run's later calls can be admitted again.",
			)
		})
	}
}
