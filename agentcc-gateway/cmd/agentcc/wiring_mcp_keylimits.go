package main

import (
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

// initMCPKeyLimits is the MCP wiring step "keylimits" (mcpWiringOrder).
// It binds deps.KeyLimits to the gateway's scoped-key spend store when
// request auth and key budgets are wired.
func initMCPKeyLimits(d *wiringDeps, deps *mcp.Deps) error {
	if d.cfg != nil && !d.cfg.MCP.Enabled {
		return nil
	}
	if d.keyStore == nil || d.keyScopeSpend == nil {
		return nil
	}
	deps.KeyLimits = &mcpKeyLimitsHolder{
		keys:  d.keyStore,
		spend: d.keyScopeSpend,
	}
	return nil
}

type mcpKeyLimitsHolder struct {
	keys  *auth.KeyStore
	spend *ks.Spend
}

func (h *mcpKeyLimitsHolder) Hold(cc *mcp.CallContext, _ int64) (mcp.BudgetHold, *mcp.Denial) {
	keyID := cc.Principal.KeyID
	if keyID == "" {
		return mcpNoHold{}, nil
	}
	key := h.keys.Get(keyID)
	if key == nil {
		return mcpNoHold{}, nil
	}
	meta := h.keys.MetadataOf(key)
	b, ok := ks.ParseBudget(meta)
	if !ok {
		return mcpNoHold{}, nil
	}
	now := time.Now()
	orgID := meta["org_id"]
	if orgID == "" {
		orgID = cc.Principal.OrgID
	}
	spent := h.spend.Spent(orgID, key.ID, b, now)
	if b.Exhausted(spent) {
		return nil, apiErrorToMCPDenial(ks.ErrBudgetExhausted(key.ID, b, spent, now))
	}
	return &mcpKeyLimitsHold{
		spend:  h.spend,
		orgID:  orgID,
		keyID:  key.ID,
		budget: b,
	}, nil
}

type mcpKeyLimitsHold struct {
	once   sync.Once
	spend  *ks.Spend
	orgID  string
	keyID  string
	budget ks.Budget
}

func (h *mcpKeyLimitsHold) Settle(billedMicros int64) {
	h.once.Do(func() {
		if billedMicros > 0 {
			h.spend.Record(h.orgID, h.keyID, h.budget, billedMicros, time.Now())
		}
	})
}

func (h *mcpKeyLimitsHold) Void() {
	h.once.Do(func() {})
}
