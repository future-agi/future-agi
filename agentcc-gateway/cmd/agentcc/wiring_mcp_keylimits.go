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
		keys:     d.keyStore,
		spend:    d.keyScopeSpend,
		inFlight: make(map[string]int64),
	}
	return nil
}

type mcpKeyLimitsHolder struct {
	keys     *auth.KeyStore
	spend    *ks.Spend
	mu       sync.Mutex
	inFlight map[string]int64 // orgID+"\x00"+keyID -> reserved micros currently in flight
}

func (h *mcpKeyLimitsHolder) Hold(cc *mcp.CallContext, micros int64) (mcp.BudgetHold, *mcp.Denial) {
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
	if micros < 0 {
		micros = 0
	}
	inflightKey := orgID + "\x00" + key.ID

	// Atomically check spent + in-flight reservations and reserve micros under h.mu
	// so concurrent calls cannot all pass the check and overshoot the key's budget.
	h.mu.Lock()
	if h.inFlight == nil {
		h.inFlight = make(map[string]int64)
	}
	spent := h.spend.Spent(orgID, key.ID, b, now)
	reserved := h.inFlight[inflightKey]
	effective := spent
	if spent != ks.SpentUnreadable {
		effective = spent + reserved
	}
	if b.Exhausted(effective) || (micros > 0 && effective != ks.SpentUnreadable && effective+micros > b.LimitMicros) {
		h.mu.Unlock()
		return nil, apiErrorToMCPDenial(ks.ErrBudgetExhausted(key.ID, b, effective, now))
	}
	h.inFlight[inflightKey] = reserved + micros
	h.mu.Unlock()

	return &mcpKeyLimitsHold{
		holder:         h,
		inflightKey:    inflightKey,
		reservedMicros: micros,
		spend:          h.spend,
		orgID:          orgID,
		keyID:          key.ID,
		budget:         b,
	}, nil
}

func (h *mcpKeyLimitsHolder) releaseInFlight(inflightKey string, micros int64) {
	if h == nil || micros <= 0 {
		return
	}
	h.mu.Lock()
	if cur := h.inFlight[inflightKey] - micros; cur > 0 {
		h.inFlight[inflightKey] = cur
	} else {
		delete(h.inFlight, inflightKey)
	}
	h.mu.Unlock()
}

type mcpKeyLimitsHold struct {
	once           sync.Once
	holder         *mcpKeyLimitsHolder
	inflightKey    string
	reservedMicros int64
	spend          *ks.Spend
	orgID          string
	keyID          string
	budget         ks.Budget
}

func (h *mcpKeyLimitsHold) Settle(billedMicros int64) {
	h.once.Do(func() {
		if billedMicros > 0 {
			h.spend.Record(h.orgID, h.keyID, h.budget, billedMicros, time.Now())
		}
		h.holder.releaseInFlight(h.inflightKey, h.reservedMicros)
	})
}

func (h *mcpKeyLimitsHold) Void() {
	h.once.Do(func() {
		h.holder.releaseInFlight(h.inflightKey, h.reservedMicros)
	})
}
