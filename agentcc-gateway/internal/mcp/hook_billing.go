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

// SettleReporter is an optional extension to BudgetHold allowing durable
// credit holders to report settlement persistence failures (e.g. Redis outage)
// instead of silently dropping debits (OME-1614).
type SettleReporter interface {
	SettleErr(billedMicros int64) error
}

type creditHoldState struct {
	holds         []BudgetHold
	card          ManagedToolPriceCard
	reservedUnits int64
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
// When Deps.ToolPrices is nil, it is a no-op. A BYO call takes no hold; it is
// refused only by Deps.SpendPause.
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
		if cc.Billing.Mode == "" {
			cc.Billing.Mode = BillingBYOK
		}
		if refuse := s.Deps().SpendPause; refuse != nil {
			return refuse(cc)
		}
		return nil
	}
	if cc.Credential.Source == "" {
		cc.Credential.Source = CredentialManaged
	}
	cc.Billing.Mode = BillingManaged
	cc.Billing.CredentialType = BillingManaged

	deps := s.Deps()
	if deps.ToolPrices == nil {
		if cc.Principal.DisallowManagedBilling {
			return &Denial{
				Type:       models.ErrTypePermission,
				Code:       "bundle_wallet_fallback_disabled",
				Message:    "Platform-managed MCP tools require wallet fallback (billing_mode=bundle_then_wallet) or an org API key",
				HTTPStatus: http.StatusForbidden,
			}
		}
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

	units := cc.Billing.Units
	if units <= 0 {
		units = 1
	}
	cc.Billing.Units = units
	upstreamMicros, billedMicros, markupMicros := card.ComputeCosts(units)
	cc.Billing.ReserveMicros = billedMicros
	cc.Billing.UpstreamMicros = upstreamMicros
	cc.Billing.BilledMicros = billedMicros
	cc.Billing.MarkupMicros = markupMicros
	cc.Billing.MarkupBps = card.MarkupBps
	cc.Billing.CostSource = "price_card"

	if billedMicros <= 0 {
		return nil
	}
	if cc.Principal.DisallowManagedBilling {
		cc.Billing.ReserveMicros = 0
		cc.Billing.UpstreamMicros = 0
		cc.Billing.BilledMicros = 0
		cc.Billing.MarkupMicros = 0
		return &Denial{
			Type:       models.ErrTypePermission,
			Code:       "bundle_wallet_fallback_disabled",
			Message:    "Platform-managed paid MCP tools require wallet fallback (billing_mode=bundle_then_wallet) or an org API key",
			HTTPStatus: http.StatusForbidden,
		}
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
		card:          card,
		reservedUnits: units,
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
		allSettled := true
		for i := len(st.holds) - 1; i >= 0; i-- {
			if sr, ok := st.holds[i].(SettleReporter); ok {
				if err := sr.SettleErr(0); err != nil {
					allSettled = false
				}
			} else {
				st.holds[i].Settle(0)
			}
		}
		cc.Billing.Settled = allSettled
		cc.Billing.SettlementPending = !allSettled
		return nil
	}

	if cc.Billing.Units > 0 && cc.Billing.Units != st.reservedUnits {
		upstreamMicros, billedMicros, markupMicros := st.card.ComputeCosts(cc.Billing.Units)
		cc.Billing.UpstreamMicros = upstreamMicros
		cc.Billing.BilledMicros = billedMicros
		cc.Billing.MarkupMicros = markupMicros
	}

	allSettled := true
	for i := len(st.holds) - 1; i >= 0; i-- {
		if sr, ok := st.holds[i].(SettleReporter); ok {
			if err := sr.SettleErr(cc.Billing.BilledMicros); err != nil {
				allSettled = false
			}
		} else {
			st.holds[i].Settle(cc.Billing.BilledMicros)
		}
	}
	cc.Billing.Settled = allSettled
	cc.Billing.SettlementPending = !allSettled
	if !allSettled {
		return &Denial{
			Type:       models.ErrTypeServer,
			Code:       "managed_billing_settlement_pending",
			Message:    "managed tool billing settlement is queued for retry after ledger outage",
			Metadata:   models.PaymentMeta{Reason: models.ReasonRedisUnavailable, RemedyHint: "retry"},
			HTTPStatus: http.StatusServiceUnavailable,
		}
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
