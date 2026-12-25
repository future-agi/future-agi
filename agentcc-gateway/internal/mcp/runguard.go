package mcp

import (
	"context"
	"errors"
	"log/slog"
	"strconv"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// The envelope refusals of mcp-denial-v1: a call past its run's envelope is
// refused (agent_envelope_exceeded), or, with on_breach=pause, refused as
// paused (agent_run_paused); nothing is parked for a person to approve.
const (
	CodeEnvelopeExceeded = "agent_envelope_exceeded"
	CodeRunPaused        = "agent_run_paused"
)

// limitSourceRunEnvelope is the limit_source of the envelope refusals.
const limitSourceRunEnvelope = "agentcc_run_envelope"

// envelopeDimensionCalls names the envelope limit a tool call is counted on:
// routing.agents.envelopes.defaults.max_calls.
const envelopeDimensionCalls = "max_calls"

// RunStates reads a run's stop marker from the run store the model path
// reads (the run budget's scopes, agentbudget.Scopes): the model path's
// agent_run_stopped refusal when the run was stopped, nil when it was not,
// or the store's error.
type RunStates interface {
	Stopped(ctx context.Context, org, scope string) (*models.APIError, error)
}

// RunCallCounter counts a run's tool calls under a cap, atomically across
// replicas (redisstate.ToolCallBudgetStore), or in the memory of the only
// gateway (redisstate.MemoryToolCallCounts). Reserve returns -1 when the
// call is admitted, a nonnegative index when the cap is reached, -2 when the
// hold id was already used. Finish settles (executed) or voids a hold once.
type RunCallCounter interface {
	Reserve(ctx context.Context, hold string, limits []redisstate.ToolCallLimit, ttl time.Duration) (index int, remaining int64, err error)
	Finish(ctx context.Context, hold string, limits []redisstate.ToolCallLimit, executed bool, ttl time.Duration) error
}

// RunGuardConfig is what the envelope run guard reads.
type RunGuardConfig struct {
	// States is the model path's run store; nil when the gateway has none
	// (no Redis), and then no run can have been stopped.
	States RunStates
	// Calls counts the run's tool calls for an envelope cap; nil refuses a
	// capped call as the store being unavailable.
	Calls RunCallCounter
	// KeyPrefix is put ahead of the envelope counter's keys (the gateway's
	// redis.prefix, as the run-budget scopes carry it).
	KeyPrefix string
}

// EnvelopeRunGuard is Deps.RunGuard over the gateway's run state. For a tool
// call in a run (budget scope, else run id: the scope the model path and the
// tool budgets key a run by) it refuses a stopped run with the model path's
// agent_run_stopped, then, when the org's envelope sets defaults.max_calls,
// counts the call and, past the cap, applies on_breach: stop (the default)
// and downgrade refuse with agent_envelope_exceeded, pause holds the call
// with agent_run_paused, and warn serves it (still counted). A call in no
// run is not read at all; a call in a run with no envelope cap is checked for
// a stop only. A run state that cannot be read fails as a model call's
// does: closed (policy_unavailable, the MCP contract's unavailable state)
// unless the org sets budgets.fail_mode=open, which serves it unchecked.
type EnvelopeRunGuard struct {
	cfg RunGuardConfig
}

// NewRunGuard returns the envelope run guard over cfg.
func NewRunGuard(cfg RunGuardConfig) *EnvelopeRunGuard {
	return &EnvelopeRunGuard{cfg: cfg}
}

// runScopeOf is the run a call is in: its budget scope, else its run id;
// "" when it names none (agentbudget's scope precedence; limits.go's).
func runScopeOf(cc *CallContext) string {
	if cc.Agent.BudgetScope != "" {
		return cc.Agent.BudgetScope
	}
	return cc.Agent.RunID
}

// runStopScopesOf returns every scope under which an operator may have stopped
// the run: BudgetScope first (matching agentbudget precedence), plus RunID when
// both are set and distinct so Owner/Admin stop-by-RunID always matches active
// runs even when a separate BudgetScope is present.
func runStopScopesOf(cc *CallContext) []string {
	primary := runScopeOf(cc)
	if primary == "" {
		return nil
	}
	scopes := []string{primary}
	if cc.Agent.RunID != "" && cc.Agent.RunID != primary {
		scopes = append(scopes, cc.Agent.RunID)
	}
	if cc.Agent.RootRunID != "" && cc.Agent.RootRunID != primary && cc.Agent.RootRunID != cc.Agent.RunID {
		scopes = append(scopes, cc.Agent.RootRunID)
	}
	return scopes
}

// runOrgOf is the org a run is kept under, as the run budget keys it: the
// principal's org, else "_".
func runOrgOf(cc *CallContext) string {
	if cc.Principal.OrgID != "" {
		return cc.Principal.OrgID
	}
	return "_"
}

// Check is step 15's run guard (reserveBudget), before any budget hold.
func (g *EnvelopeRunGuard) Check(cc *CallContext) *Denial {
	scope := runScopeOf(cc)
	if scope == "" {
		return nil
	}
	org := runOrgOf(cc)
	if g.cfg.States != nil {
		for _, stopScope := range runStopScopesOf(cc) {
			refusal, err := g.cfg.States.Stopped(cc.Context(), org, stopScope)
			if err != nil {
				if d := g.unavailable(cc, stopScope, "stop", err); d != nil {
					return runGuardDenial(d)
				}
			} else if refusal != nil {
				return runGuardDenial(DenialFromAPIError(refusal))
			}
		}
	}
	env := cc.OrgConfig.AgentEnvelopes()
	if env.Defaults.MaxCalls == nil {
		return nil
	}
	return runGuardDenial(g.count(cc, org, scope, int64(*env.Defaults.MaxCalls), env.OnBreach))
}

func runGuardDenial(d *Denial) *Denial {
	if d != nil {
		d.Layer = denialLayerRunGuard
	}
	return d
}

// runStateUnavailable is the closed answer to a run state that cannot be
// read: the MCP contract's policy_unavailable, with nothing sent.
func runStateUnavailable(err error) *Denial {
	d := &Denial{Type: models.ErrTypeServer, Code: CodePolicyUnavailable,
		Message: "The run's state could not be checked. No tool call was sent. Retry shortly."}
	if errors.Is(err, redisstate.ErrToolCallsNeedRedis) {
		d.Message = limitsNeedRedis
	}
	return d
}

// unavailable is nil (served unchecked) when the org sets
// budgets.fail_mode=open, as model calls are, else runStateUnavailable.
func (g *EnvelopeRunGuard) unavailable(cc *CallContext, scope, what string, err error) *Denial {
	if cc.OrgConfig.BudgetsFailMode() == "open" {
		slog.Warn("mcp run guard: run state unavailable; serving the tool call unchecked (budgets.fail_mode=open)",
			"request_id", cc.RequestID, "org_id", cc.Principal.OrgID, "scope", scope, "check", what, "error", err)
		return nil
	}
	slog.Warn("mcp run guard: run state unavailable; tool call refused",
		"request_id", cc.RequestID, "org_id", cc.Principal.OrgID, "scope", scope, "check", what, "error", err)
	return runStateUnavailable(err)
}

// errNoRunCounter is the count step's error when no counter is wired.
type errNoRunCounter struct{}

func (errNoRunCounter) Error() string { return "mcp run guard: no run call counter" }

// count holds one call on the run's envelope counter,
// <prefix>mre:{<org>}:<scope>:calls: its own key, apart from the tool
// budgets' mtb counter, so neither counts a call twice. The hold settles when
// the call may have executed and voids on every other exit, as the budget
// holds do. A call served past the cap (warn) is counted as well.
func (g *EnvelopeRunGuard) count(cc *CallContext, org, scope string, max int64, onBreach string) *Denial {
	if max < 0 || !models.ValidAgentID(scope) || !toolCallID.MatchString(cc.ToolCallID) || len(org) > 256 {
		return limitUnavailable()
	}
	if g.cfg.Calls == nil {
		return g.unavailable(cc, scope, "count", errNoRunCounter{})
	}
	run := g.cfg.KeyPrefix + "mre:{" + org + "}:" + scope + ":calls"
	hold := run + ":hold:" + limitDigest(cc.ToolCallID)
	ttl := scopeTTL(cc)
	limits := []redisstate.ToolCallLimit{{Key: run, Limit: max}}
	index, _, err := g.cfg.Calls.Reserve(cc.Context(), hold, limits, ttl)
	if err != nil {
		return g.unavailable(cc, scope, "count", err)
	}
	if index == -2 {
		return limitUnavailable()
	}
	if index >= 0 {
		if onBreach != "warn" {
			return envelopeBreach(scope, max, onBreach, g.cfg.States != nil)
		}
		slog.Warn("mcp run guard: tool call past the run's envelope served (on_breach=warn)",
			"request_id", cc.RequestID, "org_id", cc.Principal.OrgID, "scope", scope, "max_calls", max)
		// Counted with no ceiling: the run's count stays at or past its cap.
		limits = []redisstate.ToolCallLimit{{Key: run, Limit: -1}}
		index, _, err = g.cfg.Calls.Reserve(cc.Context(), hold, limits, ttl)
		if err != nil {
			return g.unavailable(cc, scope, "count", err)
		}
		if index != -1 {
			return limitUnavailable()
		}
	}
	h := &runEnvelopeHold{calls: g.cfg.Calls, id: hold, limits: limits, ttl: ttl}
	cc.Defer("run-envelope", func() { h.finish(cc.reachedTool()) })
	return nil
}

// newRunInNewScope is how a caller starts over: a run is keyed by its budget
// scope before its run id, and a runtime token pins the scope, so only a new
// scope gets a fresh count (or no stop marker).
const newRunInNewScope = "start a new run in a new run scope: a new x-agentcc-budget-scope if the run sends one, " +
	"else a new x-agentcc-run-id (a runtime token pins the scope, so it needs a new token with a new budget_scope)."

// raiseMaxCalls is the Owner or Admin path: the Console's Gateway > Settings >
// Run guard saves routing.agents.envelopes.defaults.max_calls through the
// org-config API, which accepts routing.agents.envelopes too, and the counter
// keeps no ceiling, so a limit above the run's counted calls admits it again.
const raiseMaxCalls = "ask an Owner or Admin to raise max_calls in Gateway > Settings > Run guard in the Console (or through the org-config API); " +
	"once the gateway applies a limit above the calls this run has counted, this run's later calls can be admitted again."

// runResumeRecovery is the Owner or Admin way to let a paused run go on:
// resume reopens the run and gives it a fresh tool-call allowance.
func runResumeRecovery(scope string) string {
	return "An Owner or Admin can resume this run, with a fresh tool-call allowance, in Connectors & MCP > Analytics & tool calls > Call log, or with POST " +
		agentbudget.RunResumePath(scope) + "."
}

// envelopeRecovery names the other ways past an envelope refusal; a paused
// call is not parked as an approval. At max_calls 0 a new run is refused as
// well.
func envelopeRecovery(max int64) string {
	if max == 0 {
		return "A new run is refused too while the limit is 0. To go on, " + raiseMaxCalls
	}
	return "To go on, " + newRunInNewScope + " Or " + raiseMaxCalls
}

// envelopeBreach refuses a call past its run's call cap: pause and stop and
// downgrade (no cheaper tool to fall back to) all refuse it; pause keeps its
// own code, and nothing is held for a person to approve, so agent_run_paused
// carries no approval link (no approve_url). All run guard refusals share the
// type payment_required (error-402-v1). The limit is read on every call,
// so the message names the limit, not a count of calls made. resumable is
// whether the gateway has the run store that a resume needs.
func envelopeBreach(scope string, max int64, onBreach string, resumable bool) *Denial {
	limit := "(routing.agents.envelopes.defaults.max_calls = " + strconv.FormatInt(max, 10) + "). No tool call was sent. "
	if onBreach == "pause" {
		recovery := envelopeRecovery(max)
		if resumable {
			recovery = runResumeRecovery(scope) + " " + recovery
		}
		return &Denial{Type: models.ErrTypePaymentRequired, Code: CodeRunPaused,
			Message: "This run is paused: it has reached its tool-call limit " + limit +
				"This refusal did not create an approval, and the Approvals page cannot release the run. " +
				recovery,
			Metadata: map[string]any{"limit_source": limitSourceRunEnvelope, "dimension": envelopeDimensionCalls, "limit": max}}
	}
	meta := map[string]any{"limit_source": limitSourceRunEnvelope, "scope": "run:" + scope,
		"dimension": envelopeDimensionCalls, "resets_at": nil}
	// At max_calls 0 a new run is refused too, so the hint is left out.
	if max > 0 {
		meta["remedy_hint"] = "start_new_run"
	}
	return &Denial{Type: models.ErrTypePaymentRequired, Code: CodeEnvelopeExceeded,
		Message:  "This run has reached its tool-call limit " + limit + envelopeRecovery(max),
		Metadata: meta}
}

// runEnvelopeHold is one call's hold on its run's envelope counter, finished
// exactly once, on a context of its own so a cancelled request still frees
// it. A failed finish keeps the count: an ambiguous call never reopens room.
type runEnvelopeHold struct {
	calls  RunCallCounter
	id     string
	limits []redisstate.ToolCallLimit
	ttl    time.Duration
	once   sync.Once
}

func (h *runEnvelopeHold) finish(executed bool) {
	h.once.Do(func() {
		_ = h.calls.Finish(context.Background(), h.id, h.limits, executed, h.ttl)
	})
}
