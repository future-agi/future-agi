package server

import (
	"cmp"
	"context"
	"net/http"
	"slices"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A run that was stopped gets no answer of a model on any API. Chat, embeddings and
// rerank read the stop with the run's budget (agentbudget), /v1/messages does in
// messagesRunCeiling, and the routes of callCapGate do there. The others call
// stoppedRunRefusal before the call goes to a provider.

// stoppedRunRefusal refuses a call in a run that was stopped, and puts the run that r
// names into rc for the log. body is the JSON body that can name it too, nil for none.
func (h *Handlers) stoppedRunRefusal(ctx context.Context, r *http.Request, rc *models.RequestContext, body []byte, orgCfg *tenant.OrgConfig) *models.APIError {
	if rc.Agent.RunID != "" || rc.Agent.BudgetScope != "" { // read already
		return h.stopOf(ctx, rc, orgCfg, messagesRunScope(rc))
	}
	carrier := capGateCarrier(body)
	var in agentInput
	in.scanHeaders(r.Header)
	_ = in.readBody(carrier) // what was sent, valid or not
	if in.sentRun() == "" && !in.anyAlias && rc.Runtime == nil {
		return nil
	}
	view := rc.CloneRequest()
	defer view.Release()
	if h.parseAgentContext(view, r, carrier) != nil {
		return h.stopOf(ctx, rc, orgCfg, cmp.Or(runtimeScope(rc), in.sentRun()))
	}
	rc.NamedRun = namedRunOf(&view.Agent)
	return h.stopOf(ctx, rc, orgCfg, messagesRunScope(view))
}

// stopOf is the 402 agent_run_stopped of a call in scope, nil when it was not stopped.
func (h *Handlers) stopOf(ctx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, scope string) *models.APIError {
	_, refusal := h.storedRun(ctx, rc, orgCfg, scope)
	return refusal
}

// storedRun reads what the run store holds on scope, with the refusal of a run that was
// stopped. Without a run budget or a store nothing can be held on a run. A store that
// cannot be read fails as the run budget fails: closed (503 budget_state_unavailable)
// unless the org sets budgets.fail_mode=open.
func (h *Handlers) storedRun(ctx context.Context, rc *models.RequestContext, orgCfg *tenant.OrgConfig, scope string) (redisstate.AgentBudgetState, *models.APIError) {
	none := redisstate.AgentBudgetState{LimitMicros: redisstate.AgentBudgetNoLimit}
	rb, _ := runBudgets.Load(h)
	budget, ok := rb.(interface{ Scopes() *agentbudget.Scopes })
	if scope == "" || !ok || budget.Scopes() == nil {
		return none, nil
	}
	st, err := budget.Scopes().Peek(ctx, messagesRunOrg(rc), scope)
	if err != nil {
		if orgCfg.BudgetsFailMode() == "open" {
			return none, nil
		}
		return none, agentbudget.ErrBudgetStateUnavailable(scope)
	}
	if st.Stopped {
		return st, agentbudget.ErrRunStopped(scope, st.StopReason)
	}
	return st, nil
}

// stoppedMeanwhile reports whether rc's run was stopped while its call was under way:
// then nothing more is sent for it, no retry and no fallback. The stop was read before
// the call began, so a store that cannot be read now changes nothing. On the routes that
// leave rc.Agent empty, or have only the headers' run there, the run is in rc.NamedRun.
func (h *Handlers) stoppedMeanwhile(ctx context.Context, rc *models.RequestContext, kind models.AttemptKind) bool {
	rb, _ := runBudgets.Load(h)
	budget, ok := rb.(interface{ Scopes() *agentbudget.Scopes })
	if kind == models.AttemptPrimary || !ok || budget.Scopes() == nil {
		return false
	}
	scope, named := messagesRunScope(rc), ""
	if runtimeScope(rc) == "" {
		named = cmp.Or(rc.NamedRun.BudgetScope, rc.NamedRun.RunID)
	}
	for _, run := range slices.Compact([]string{scope, named}) {
		if run == "" {
			continue
		}
		if st, err := budget.Scopes().Peek(ctx, messagesRunOrg(rc), run); err == nil && st.Stopped {
			return true
		}
	}
	return false
}

func namedRunOf(a *models.AgentContext) models.NamedRun {
	return models.NamedRun{RunID: a.RunID, ParentRunID: a.ParentRunID, RootRunID: a.RootRunID, BudgetScope: a.BudgetScope}
}

// sentRun is the run that the request names, by the run budget's precedence: the budget
// scope, else the run id. "" for none, or one that cannot be a run's.
func (in *agentInput) sentRun() string {
	for _, slot := range [...]int{models.AgentFieldBudgetScope, slotLedgerID, models.AgentFieldRunID} {
		for ns := nsAgentcc; ns <= nsOmega; ns++ {
			for _, sent := range [...]string{in.hdr[ns][slot], in.body[ns][slot]} {
				if models.ValidAgentID(sent) {
					return sent
				}
			}
		}
	}
	return ""
}
