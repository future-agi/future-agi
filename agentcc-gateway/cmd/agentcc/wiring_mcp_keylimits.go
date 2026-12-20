package main

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"net/http"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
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
	holdTTL := defaultMCPCreditHoldTTL
	if d.cfg != nil && d.cfg.Managed.HoldTTL > 0 {
		holdTTL = d.cfg.Managed.HoldTTL
	}
	var inFlightStore *redisstate.MCPKeyInFlightStore
	if d.redis != nil {
		inFlightStore = redisstate.NewMCPKeyInFlightStore(d.redis, redisKeyPrefix(d.cfg))
	}
	deps.KeyLimits = &mcpKeyLimitsHolder{
		keys:          d.keyStore,
		spend:         d.keyScopeSpend,
		inFlightStore: inFlightStore,
		holdTTL:       holdTTL,
		inFlight:      make(map[string]int64),
	}
	return nil
}

const mcpKeyInFlightErrorReleaseTimeout = 500 * time.Millisecond

type mcpKeyInFlightStore interface {
	Reserve(ctx context.Context, orgID, keyID, holdID string, micros, room int64, ttl time.Duration, now time.Time) (allowed bool, curInFlight int64, err error)
	Release(ctx context.Context, orgID, keyID, holdID string) error
}

type mcpKeyLimitsHolder struct {
	keys          *auth.KeyStore
	spend         *ks.Spend
	inFlightStore mcpKeyInFlightStore
	holdTTL       time.Duration

	nonceOnce sync.Once
	nonce     string
	seq       atomic.Uint64

	mu       sync.Mutex
	inFlight map[string]int64 // orgID+"\x00"+keyID -> reserved micros currently in flight (single-node fallback)
}

func (h *mcpKeyLimitsHolder) instanceNonce() string {
	h.nonceOnce.Do(func() {
		var buf [8]byte
		if _, err := rand.Read(buf[:]); err == nil {
			h.nonce = hex.EncodeToString(buf[:])
		} else {
			h.nonce = fmt.Sprintf("%d", time.Now().UnixNano())
		}
	})
	return h.nonce
}

func (h *mcpKeyLimitsHolder) nextHoldID(cc *mcp.CallContext) string {
	base := cc.ToolCallID
	if base == "" {
		base = cc.RequestID
	}
	if base == "" {
		base = "kl"
	}
	return fmt.Sprintf("%s#%s:%d", base, h.instanceNonce(), h.seq.Add(1))
}

func (h *mcpKeyLimitsHolder) effectiveTTL() time.Duration {
	if h.holdTTL > 0 {
		return h.holdTTL
	}
	return defaultMCPCreditHoldTTL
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

	if h.inFlightStore != nil {
		spent := h.spend.Spent(orgID, key.ID, b, now)
		if b.Exhausted(spent) || (micros > 0 && spent != ks.SpentUnreadable && spent+micros > b.LimitMicros) {
			return nil, apiErrorToMCPDenial(ks.ErrBudgetExhausted(key.ID, b, spent, now))
		}
		var holdEntryID string
		if micros > 0 {
			holdEntryID = h.nextHoldID(cc)
			ttl := h.effectiveTTL()
			room := b.LimitMicros - spent

			ctx := cc.Context()
			if ctx == nil {
				ctx = context.Background()
			}
			opCtx, cancel := context.WithTimeout(ctx, mcpCreditSettleTimeout)
			defer cancel()

			allowed, curInFlight, err := h.inFlightStore.Reserve(opCtx, orgID, key.ID, holdEntryID, micros, room, ttl, now)
			if err != nil {
				// Best-effort cleanup in case the Lua script ran before a timeout or
				// transport error so the hold does not linger until TTL.
				if !errors.Is(err, redisstate.ErrCircuitOpen) {
					h.releaseInFlightWithTimeout(orgID, key.ID, inflightKey, holdEntryID, micros, mcpKeyInFlightErrorReleaseTimeout)
				}
				return nil, &mcp.Denial{
					Type:       models.ErrTypeServer,
					Code:       "managed_billing_unavailable",
					Message:    "Managed billing is temporarily unavailable. Retry shortly, or use your own provider keys.",
					Metadata:   models.PaymentMeta{Reason: models.ReasonRedisUnavailable, RemedyHint: "retry"},
					HTTPStatus: http.StatusServiceUnavailable,
				}
			}
			if !allowed {
				return nil, apiErrorToMCPDenial(ks.ErrBudgetExhausted(key.ID, b, spent+curInFlight, now))
			}

			// Guard the tiny window where a concurrent replica settled spend and
			// released its in-flight hold between our pre-script Spent read and Lua.
			spentAfter := h.spend.Spent(orgID, key.ID, b, time.Now())
			if spentAfter == ks.SpentUnreadable || (spentAfter > spent && spentAfter+curInFlight > b.LimitMicros) {
				h.releaseInFlight(orgID, key.ID, inflightKey, holdEntryID, micros)
				effective := spentAfter
				if spentAfter != ks.SpentUnreadable {
					effective = spentAfter + max(curInFlight-micros, 0)
				}
				return nil, apiErrorToMCPDenial(ks.ErrBudgetExhausted(key.ID, b, effective, now))
			}
		}

		return &mcpKeyLimitsHold{
			holder:         h,
			inflightKey:    inflightKey,
			holdEntryID:    holdEntryID,
			reservedMicros: micros,
			spend:          h.spend,
			orgID:          orgID,
			keyID:          key.ID,
			budget:         b,
		}, nil
	}

	// Single-node in-memory fallback when Redis is not configured: atomically
	// check spent + in-flight reservations and reserve micros under h.mu.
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

func (h *mcpKeyLimitsHolder) releaseInFlight(orgID, keyID, inflightKey, holdEntryID string, micros int64) {
	h.releaseInFlightWithTimeout(orgID, keyID, inflightKey, holdEntryID, micros, mcpCreditSettleTimeout)
}

func (h *mcpKeyLimitsHolder) releaseInFlightWithTimeout(orgID, keyID, inflightKey, holdEntryID string, micros int64, timeout time.Duration) {
	if h == nil || micros <= 0 {
		return
	}
	if h.inFlightStore != nil && holdEntryID != "" {
		if timeout <= 0 {
			timeout = mcpCreditSettleTimeout
		}
		ctx, cancel := context.WithTimeout(context.Background(), timeout)
		defer cancel()
		_ = h.inFlightStore.Release(ctx, orgID, keyID, holdEntryID)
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
	holdEntryID    string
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
		h.holder.releaseInFlight(h.orgID, h.keyID, h.inflightKey, h.holdEntryID, h.reservedMicros)
	})
}

func (h *mcpKeyLimitsHold) Void() {
	h.once.Do(func() {
		h.holder.releaseInFlight(h.orgID, h.keyID, h.inflightKey, h.holdEntryID, h.reservedMicros)
	})
}
