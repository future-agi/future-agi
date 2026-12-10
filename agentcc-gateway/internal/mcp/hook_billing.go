package mcp

import (
	"net/http"
	"strings"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Steps 14 and 19 (credits) of the tools/call chain (chain.go).
const (
	hookReserveCredits = "reserveCredits"
	hookSettleCredits  = "settleCredits"
)

type creditHoldState struct {
	holds         []BudgetHold
	freeOnFailure bool
	done          bool
}

// activeCreditHolds tracks open credit holds per CallContext so settleCredits
// settles them at step 19 and a finalizer voids them on any earlier exit.
var activeCreditHolds = struct {
	mu sync.Mutex
	m  map[*CallContext]*creditHoldState
}{m: map[*CallContext]*creditHoldState{}}

func isManagedBillingCall(cc *CallContext) bool {
	return cc.Upstream.Managed ||
		cc.Credential.Source == CredentialManaged ||
		cc.Billing.Mode == BillingManaged ||
		cc.Billing.CredentialType == BillingManaged
}

// reserveCredits resolves the active managed tool price card, stamps the
// billing fields on cc, and takes fail-closed holds in order: SpendGuard,
// KeyLimits, and Credits. On any refusal, earlier holds are voided immediately.
// When Deps.ToolPrices is nil or the call is BYO, it is a no-op.
// Keep observeHook as its first statement.
func reserveCredits(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookReserveCredits)
	// Stamp Upstream.Managed from the live tenant pool / org server metadata
	// before checking isManagedBillingCall so platform-managed MCP servers
	// (fagi.* or managed_by_platform org servers) can never bypass billing (F6).
	if !cc.Upstream.Managed && cc.Upstream.ServerID != "" && isManagedUpstreamServer(cc, cc.Upstream.ServerID) {
		cc.Upstream.Managed = true
	}
	if !isManagedBillingCall(cc) {
		return nil
	}
	if cc.Credential.Source == "" {
		cc.Credential.Source = CredentialManaged
	}
	cc.Billing.Mode = BillingManaged
	cc.Billing.CredentialType = BillingManaged

	deps := s.Deps()
	if deps.ToolPrices == nil {
		return nil
	}

	card, ok := deps.ToolPrices.Lookup(cc.Upstream.ServerID, cc.Tool.UpstreamName)
	if !ok && cc.OrgConfig != nil && cc.Upstream.ServerID != "" {
		if cfg, exists := cc.OrgConfig.MCPServer(cc.Upstream.ServerID); exists && cfg.CatalogRef != "" {
			if appID, _, found := strings.Cut(cfg.CatalogRef, "/"); found && appID != "" {
				card, ok = deps.ToolPrices.Lookup(appID, cc.Tool.UpstreamName)
			}
		}
	}
	if !ok {
		// Fail closed: never serve a platform-managed tool call unbilled when
		// no price card is configured.
		return &Denial{
			Type:       models.ErrTypeServer,
			Code:       "managed_price_missing",
			Message:    "managed tool pricing is unavailable for this tool",
			HTTPStatus: http.StatusServiceUnavailable,
		}
	}

	upstreamMicros, billedMicros, markupMicros := card.ComputeCosts(1)
	cc.Billing.ReserveMicros = billedMicros
	cc.Billing.UpstreamMicros = upstreamMicros
	cc.Billing.BilledMicros = billedMicros
	cc.Billing.MarkupMicros = markupMicros
	cc.Billing.MarkupBps = card.MarkupBps
	cc.Billing.CostSource = "price_table"

	if billedMicros <= 0 {
		return nil
	}

	holders := []Holder{deps.SpendGuard, deps.KeyLimits, deps.Credits}
	taken := make([]BudgetHold, 0, len(holders))
	for _, holder := range holders {
		if holder == nil {
			continue
		}
		hold, d := holder.Hold(cc, billedMicros)
		if d != nil {
			for i := len(taken) - 1; i >= 0; i-- {
				taken[i].Void()
			}
			cc.Billing.UpstreamMicros = 0
			cc.Billing.BilledMicros = 0
			cc.Billing.MarkupMicros = 0
			return d
		}
		if hold != nil {
			taken = append(taken, hold)
		}
	}

	state := &creditHoldState{
		holds:         taken,
		freeOnFailure: card.FreeOnFailure,
	}
	activeCreditHolds.mu.Lock()
	activeCreditHolds.m[cc] = state
	activeCreditHolds.mu.Unlock()

	cc.Defer("managed-credits", func() {
		activeCreditHolds.mu.Lock()
		st, exists := activeCreditHolds.m[cc]
		if exists {
			delete(activeCreditHolds.m, cc)
		}
		activeCreditHolds.mu.Unlock()
		if !exists || st.done {
			return
		}
		st.done = true
		for i := len(st.holds) - 1; i >= 0; i-- {
			st.holds[i].Void()
		}
	})
	return nil
}

// settleCredits settles the credit holds taken in reserveCredits (step 19).
// Failed upstream calls with free_on_failure=true settle at $0.
// Keep observeHook as its first statement.
func settleCredits(_ *Server, cc *CallContext) *Denial {
	observeHook(cc, hookSettleCredits)
	activeCreditHolds.mu.Lock()
	st, exists := activeCreditHolds.m[cc]
	if exists {
		delete(activeCreditHolds.m, cc)
	}
	activeCreditHolds.mu.Unlock()
	if !exists || st.done {
		return nil
	}
	st.done = true

	if !cc.Dispatched && !cc.Executed {
		cc.Billing.UpstreamMicros = 0
		cc.Billing.BilledMicros = 0
		cc.Billing.MarkupMicros = 0
		for i := len(st.holds) - 1; i >= 0; i-- {
			st.holds[i].Void()
		}
		return nil
	}

	if cc.IsError && st.freeOnFailure {
		cc.Billing.UpstreamMicros = 0
		cc.Billing.BilledMicros = 0
		cc.Billing.MarkupMicros = 0
		cc.Billing.Settled = true
		for i := len(st.holds) - 1; i >= 0; i-- {
			st.holds[i].Settle(0)
		}
		return nil
	}

	cc.Billing.Settled = true
	for i := len(st.holds) - 1; i >= 0; i-- {
		st.holds[i].Settle(cc.Billing.BilledMicros)
	}
	return nil
}

// refuseManaged is the default Credits: with no ledger installed a managed
// call is refused as billing unavailable, never served unbilled.
type refuseManaged struct{}

func (refuseManaged) Hold(*CallContext, int64) (BudgetHold, *Denial) {
	return nil, &Denial{
		Type:     models.ErrTypeServer,
		Code:     "managed_billing_unavailable",
		Message:  "managed tool billing is unavailable",
		Metadata: models.PaymentMeta{Reason: models.ReasonRedisUnavailable},
	}
}
