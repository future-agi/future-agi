package main

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/models"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/plugins/spendguard"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

const (
	defaultMCPToolPriceRefreshInterval = 60 * time.Second
	defaultMCPCreditHoldTTL            = 5 * time.Minute
	mcpCreditSettleTimeout             = 5 * time.Second
)

// initMCPBilling is the MCP wiring step "billing" (mcpWiringOrder).
// It wires the managed tool price table (with periodic refresh from Django's
// internal tool-price-cards feed when mcp.django.base_url is configured),
// the managed credits ledger holder, and the managed spend guard holder.
func initMCPBilling(d *wiringDeps, deps *mcp.Deps) error {
	if d.cfg != nil && !d.cfg.MCP.Enabled {
		return nil
	}

	markupBps := 0
	if d.cfg != nil {
		markupBps = d.cfg.Managed.ToolMarkupBps()
	}
	deps.ToolPrices = mcp.DefaultManagedToolPriceTableWithMarkup(markupBps)

	if d.cfg != nil && len(d.cfg.MCP.ManagedServers) > 0 {
		deps.ManagedServers = newConfigManagedServers(d.cfg.MCP.ManagedServers)
	}

	if d.cfg != nil {
		if djangoURL := strings.TrimRight(strings.TrimSpace(d.cfg.MCP.Django.BaseURL), "/"); djangoURL != "" {
			endpoint := djangoURL + "/agentcc/internal/mcp/tool-price-cards/"
			secret := strings.TrimSpace(d.cfg.MCP.Django.InternalTokenSecret)
			table := deps.ToolPrices
			d.afterServer(func() error {
				ctx := d.ctx
				if ctx == nil {
					ctx = context.Background()
				}
				httpClient := &http.Client{Timeout: 10 * time.Second}
				table.StartAutoRefresh(ctx, httpClient, endpoint, secret, defaultMCPToolPriceRefreshInterval)
				return nil
			})
		}
	}

	if d.orgLedger != nil {
		holdTTL := defaultMCPCreditHoldTTL
		grantOnly := false
		retryAfter := 5
		if d.cfg != nil {
			if d.cfg.Managed.HoldTTL > 0 {
				holdTTL = d.cfg.Managed.HoldTTL
			}
			grantOnly = d.cfg.Managed.GrantOnlyCredits
			if d.cfg.Managed.AccountMissingRetryAfter > 0 {
				retryAfter = max(1, int(d.cfg.Managed.AccountMissingRetryAfter.Seconds()))
			}
		}
		var pendingStore *redisstate.MCPPendingSettlementStore
		if d.redis != nil {
			pendingStore = redisstate.NewMCPPendingSettlementStore(d.redis.WithOwnBreaker(), redisKeyPrefix(d.cfg))
		}
		holder := &mcpOrgCreditsHolder{
			ledger:       d.orgLedger,
			holdTTL:      holdTTL,
			grantOnly:    grantOnly,
			retryAfter:   retryAfter,
			pendingStore: pendingStore,
			ctx:          d.ctx,
		}
		deps.Credits = holder
		d.afterServer(func() error {
			holder.setMetrics(d.metrics)
			if holder.pendingStore != nil {
				holder.startPendingReplay(d.ctx)
			}
			return nil
		})
	}

	if d.spendGuard != nil {
		deps.SpendGuard = &mcpSpendGuardHolder{guard: d.spendGuard}
	}

	return nil
}

const (
	metricMCPCreditSettlementFailures = "agentcc_mcp_credit_settlement_failures_total"
	metricMCPCreditClamped            = "agentcc_mcp_credit_clamped_total"
	metricMCPPlatformLossMicros       = "agentcc_mcp_platform_loss_micros_total"
)

type pendingMCPSettlement struct {
	orgID  string
	holdID string
	void   bool
	rec    billing.Settlement
}

type durableMCPSettlement struct {
	OrgID  string             `json:"org_id"`
	HoldID string             `json:"hold_id"`
	Void   bool               `json:"void,omitempty"`
	Rec    billing.Settlement `json:"rec"`
}

type mcpOrgCreditsHolder struct {
	ledger       *creditsplugin.OrgLedger
	holdTTL      time.Duration
	grantOnly    bool
	retryAfter   int
	pendingStore *redisstate.MCPPendingSettlementStore
	ctx          context.Context

	metricsMu sync.RWMutex
	metrics   *metrics.Registry

	flushMu       sync.Mutex
	pendingMu     sync.Mutex
	pending       []pendingMCPSettlement
	retryActive   bool
	retryInterval time.Duration
}

func (h *mcpOrgCreditsHolder) setMetrics(reg *metrics.Registry) {
	if h == nil {
		return
	}
	h.metricsMu.Lock()
	h.metrics = reg
	h.metricsMu.Unlock()
}

func (h *mcpOrgCreditsHolder) metricsRegistry() *metrics.Registry {
	if h == nil {
		return nil
	}
	h.metricsMu.RLock()
	reg := h.metrics
	h.metricsMu.RUnlock()
	return reg
}

func (h *mcpOrgCreditsHolder) recordSettlementFailure(op, phase string) {
	if reg := h.metricsRegistry(); reg != nil {
		reg.CounterInc(
			metricMCPCreditSettlementFailures,
			"Total MCP managed credit settle/void failures",
			map[string]string{"op": op, "phase": phase},
		)
	}
}

func (h *mcpOrgCreditsHolder) recordClampedLoss(lossMicros int64) {
	reg := h.metricsRegistry()
	if reg == nil {
		return
	}
	reg.CounterInc(
		metricMCPCreditClamped,
		"Total managed MCP tool settlements clamped to available credits",
		nil,
	)
	if lossMicros > 0 {
		reg.CounterAdd(
			metricMCPPlatformLossMicros,
			"Total platform loss in microdollars from clamped managed MCP tool settlements",
			nil,
			lossMicros,
		)
	}
}

func pendingSettlementField(orgID, holdID string) string {
	return orgID + "\x00" + holdID
}

func (h *mcpOrgCreditsHolder) savePendingRedis(ctx context.Context, item pendingMCPSettlement) bool {
	if h.pendingStore == nil {
		return false
	}
	raw, err := json.Marshal(durableMCPSettlement{
		OrgID:  item.orgID,
		HoldID: item.holdID,
		Void:   item.void,
		Rec:    item.rec,
	})
	if err != nil {
		return false
	}
	opCtx, cancel := context.WithTimeout(ctx, mcpCreditSettleTimeout)
	defer cancel()
	return h.pendingStore.Save(opCtx, pendingSettlementField(item.orgID, item.holdID), raw) == nil
}

func (h *mcpOrgCreditsHolder) ensureRetryLoopLocked() (start bool, interval time.Duration) {
	if h.retryActive {
		return false, 0
	}
	h.retryActive = true
	interval = h.retryInterval
	if interval <= 0 {
		interval = time.Second
	}
	return true, interval
}

func (h *mcpOrgCreditsHolder) enqueuePending(item pendingMCPSettlement) {
	persisted := false
	if h.pendingStore != nil {
		baseCtx := h.ctx
		if baseCtx == nil {
			baseCtx = context.Background()
		}
		persisted = h.savePendingRedis(baseCtx, item)
	}

	h.pendingMu.Lock()
	if !persisted {
		// Fall back to in-memory queueing when Redis is unconfigured or unreachable.
		h.pending = append(h.pending, item)
	}
	startLoop, interval := h.ensureRetryLoopLocked()
	h.pendingMu.Unlock()
	if startLoop {
		go h.retryLoop(interval)
	}
}

func (h *mcpOrgCreditsHolder) startPendingReplay(ctx context.Context) {
	if h == nil || h.pendingStore == nil {
		return
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if h.PendingCount() == 0 {
		return
	}
	flushCtx, cancel := context.WithTimeout(ctx, mcpCreditSettleTimeout)
	remaining := h.FlushPending(flushCtx)
	cancel()
	if remaining > 0 {
		h.pendingMu.Lock()
		startLoop, interval := h.ensureRetryLoopLocked()
		h.pendingMu.Unlock()
		if startLoop {
			go h.retryLoop(interval)
		}
	}
}

func (h *mcpOrgCreditsHolder) retryLoop(interval time.Duration) {
	baseCtx := h.ctx
	if baseCtx == nil {
		baseCtx = context.Background()
	}
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-baseCtx.Done():
			h.pendingMu.Lock()
			h.retryActive = false
			h.pendingMu.Unlock()
			return
		case <-ticker.C:
			ctx, cancel := context.WithTimeout(baseCtx, mcpCreditSettleTimeout)
			remaining := h.FlushPending(ctx)
			cancel()
			if remaining == 0 {
				h.pendingMu.Lock()
				if len(h.pending) == 0 {
					h.retryActive = false
					h.pendingMu.Unlock()
					return
				}
				h.pendingMu.Unlock()
			}
		}
	}
}

// PendingCount returns how many MCP settlements are queued awaiting ledger recovery.
func (h *mcpOrgCreditsHolder) PendingCount() int {
	h.pendingMu.Lock()
	memCount := len(h.pending)
	h.pendingMu.Unlock()

	if h.pendingStore == nil || !h.pendingStore.Available() {
		return memCount
	}
	ctx, cancel := context.WithTimeout(context.Background(), mcpCreditSettleTimeout)
	defer cancel()
	n, err := h.pendingStore.Len(ctx)
	if err != nil {
		return memCount
	}
	return memCount + int(n)
}

func (h *mcpOrgCreditsHolder) replayItem(ctx context.Context, item pendingMCPSettlement) (billing.SettleResult, error) {
	if item.void {
		return h.ledger.Void(ctx, item.orgID, item.holdID, item.rec)
	}
	return h.ledger.Settle(ctx, item.orgID, item.holdID, item.rec)
}

// FlushPending attempts to durably commit every queued settlement/void to the
// ledger and returns the number of items still pending.
func (h *mcpOrgCreditsHolder) FlushPending(ctx context.Context) int {
	h.flushMu.Lock()
	defer h.flushMu.Unlock()

	h.pendingMu.Lock()
	batch := append([]pendingMCPSettlement(nil), h.pending...)
	h.pending = nil
	h.pendingMu.Unlock()

	var failedMem []pendingMCPSettlement
	for _, item := range batch {
		res, err := h.replayItem(ctx, item)
		if err != nil {
			op := "settle"
			if item.void {
				op = "void"
			}
			h.recordSettlementFailure(op, "retry")
			// Promote to Redis if Redis has recovered while the ledger is still failing.
			if !h.savePendingRedis(ctx, item) {
				failedMem = append(failedMem, item)
			}
			continue
		}
		if !item.void && (res.Clamped || res.PlatformLossMicros > 0) {
			h.recordClampedLoss(res.PlatformLossMicros)
		}
	}
	if len(failedMem) > 0 {
		h.pendingMu.Lock()
		h.pending = append(failedMem, h.pending...)
		h.pendingMu.Unlock()
	}

	if h.pendingStore != nil {
		entries, err := h.pendingStore.All(ctx)
		if err == nil && len(entries) > 0 {
			fields := make([]string, 0, len(entries))
			for f := range entries {
				fields = append(fields, f)
			}
			sort.Strings(fields)
			for _, field := range fields {
				var rec durableMCPSettlement
				if err := json.Unmarshal([]byte(entries[field]), &rec); err != nil {
					slog.Error("mcp: dropping corrupt durable settlement entry", "field", field, "error", err)
					_ = h.pendingStore.Delete(ctx, field)
					continue
				}
				item := pendingMCPSettlement{
					orgID:  rec.OrgID,
					holdID: rec.HoldID,
					void:   rec.Void,
					rec:    rec.Rec,
				}
				res, err := h.replayItem(ctx, item)
				if err != nil {
					op := "settle"
					if item.void {
						op = "void"
					}
					h.recordSettlementFailure(op, "retry")
					continue
				}
				if !item.void && (res.Clamped || res.PlatformLossMicros > 0) {
					h.recordClampedLoss(res.PlatformLossMicros)
				}
				if delErr := h.pendingStore.Delete(ctx, field); delErr != nil {
					slog.Warn("mcp: failed to clear replayed durable settlement", "hold_id", item.holdID, "error", delErr)
				}
			}
		}
	}

	return h.PendingCount()
}

func (h *mcpOrgCreditsHolder) Hold(cc *mcp.CallContext, micros int64) (mcp.BudgetHold, *mcp.Denial) {
	orgID := strings.TrimSpace(cc.Principal.OrgID)
	if orgID == "" {
		return nil, &mcp.Denial{
			Type:       models.ErrTypePermission,
			Code:       "managed_org_required",
			Message:    "Managed requests need an API key bound to an organization.",
			HTTPStatus: http.StatusForbidden,
		}
	}
	holdID := cc.ToolCallID
	if holdID == "" {
		holdID = cc.RequestID
	}
	ctx := cc.Context()
	if ctx == nil {
		ctx = context.Background()
	}

	res, err := h.ledger.Reserve(ctx, orgID, holdID, micros, h.holdTTL, billing.ReserveNew)
	if err != nil {
		return nil, &mcp.Denial{
			Type:       models.ErrTypeServer,
			Code:       "managed_billing_unavailable",
			Message:    "Managed billing is temporarily unavailable. Retry shortly, or use your own provider keys.",
			Metadata:   models.PaymentMeta{Reason: models.ReasonRedisUnavailable, RemedyHint: "retry"},
			HTTPStatus: http.StatusServiceUnavailable,
		}
	}

	switch res.Status {
	case billing.ReserveOK:
		units := cc.Billing.Units
		if units <= 0 {
			units = 1
		}
		return &mcpOrgCreditHold{
			holder:         h,
			ledger:         h.ledger,
			orgID:          orgID,
			holdID:         holdID,
			requestID:      cc.RequestID,
			keyID:          cc.Principal.KeyID,
			serverID:       cc.Upstream.ServerID,
			toolName:       cc.Tool.UpstreamName,
			managed:        cc.Upstream.Managed,
			units:          units,
			holdMicros:     micros,
			upstreamMicros: cc.Billing.UpstreamMicros,
			markupMicros:   cc.Billing.MarkupMicros,
			markupBps:      cc.Billing.MarkupBps,
		}, nil
	case billing.ReserveNoAccount:
		_ = h.ledger.MarkNeedsPush(ctx, orgID)
		return nil, &mcp.Denial{
			Type:          models.ErrTypeServer,
			Code:          "managed_billing_unavailable",
			Message:       "Your organization's managed credit balance is being restored. Retry shortly.",
			Metadata:      models.PaymentMeta{Reason: models.ReasonAccountStateMissing, RemedyHint: "retry", RetryAfterSec: h.retryAfter},
			RetryAfterSec: h.retryAfter,
			HTTPStatus:    http.StatusServiceUnavailable,
		}
	case billing.ReserveExhausted:
		required := billing.MicrosToUSD(micros)
		available := billing.MicrosToUSD(max(res.Account.AvailableMicros(), 0))
		return nil, &mcp.Denial{
			Type:    models.ErrTypePaymentRequired,
			Code:    "managed_credits_exhausted",
			Message: models.CreditsExhaustedMessage(res.Account.GrantedMicros <= 0, h.grantOnly),
			Metadata: models.PaymentMeta{
				LimitSource:  models.LimitSourceCredits,
				RemedyHint:   "add_credits",
				RequiredUSD:  &required,
				AvailableUSD: &available,
				Scope:        models.ScopeOrg,
			},
			HTTPStatus: http.StatusPaymentRequired,
		}
	case billing.ReserveInFlight:
		required := billing.MicrosToUSD(micros)
		available := billing.MicrosToUSD(max(res.Account.AvailableMicros(), 0))
		return nil, &mcp.Denial{
			Type:    models.ErrTypePaymentRequired,
			Code:    "managed_credits_insufficient",
			Message: models.CreditsInFlightMessage(h.grantOnly),
			Metadata: models.PaymentMeta{
				LimitSource:   models.LimitSourceInFlight,
				RemedyHint:    "retry",
				RetryAfterSec: 2,
				RequiredUSD:   &required,
				AvailableUSD:  &available,
				Scope:         models.ScopeOrg,
			},
			RetryAfterSec: 2,
			HTTPStatus:    http.StatusPaymentRequired,
		}
	default:
		required := billing.MicrosToUSD(micros)
		available := billing.MicrosToUSD(max(res.Account.AvailableMicros(), 0))
		return nil, &mcp.Denial{
			Type:    models.ErrTypePaymentRequired,
			Code:    "managed_credits_insufficient",
			Message: models.CreditsInsufficientMessage("tool call", available, required, true, h.grantOnly),
			Metadata: models.PaymentMeta{
				LimitSource:  models.LimitSourceCredits,
				RemedyHint:   "add_credits",
				RequiredUSD:  &required,
				AvailableUSD: &available,
				Scope:        models.ScopeOrg,
			},
			HTTPStatus: http.StatusPaymentRequired,
		}
	}
}

type mcpOrgCreditHold struct {
	once           sync.Once
	holder         *mcpOrgCreditsHolder
	ledger         *creditsplugin.OrgLedger
	orgID          string
	holdID         string
	requestID      string
	keyID          string
	serverID       string
	toolName       string
	managed        bool
	units          int64
	holdMicros     int64
	upstreamMicros int64
	markupMicros   int64
	markupBps      int
	settleErr      error
}

func mcpExecutionMeterDimension(managed bool) string {
	if managed {
		return "mcp_managed_calls"
	}
	return "mcp_byo_calls"
}

func (h *mcpOrgCreditHold) Settle(billedMicros int64) {
	_ = h.SettleErr(billedMicros)
}

func (h *mcpOrgCreditHold) SettleErr(billedMicros int64) error {
	h.once.Do(func() {
		ctx, cancel := context.WithTimeout(context.Background(), mcpCreditSettleTimeout)
		defer cancel()
		upstream := h.upstreamMicros
		markup := h.markupMicros
		if billedMicros <= 0 {
			billedMicros = 0
			upstream = 0
			markup = 0
		} else if h.holdMicros > 0 && billedMicros != h.holdMicros {
			// Recompute proportional upstream/markup if final units changed after reserve.
			if h.markupBps > 0 {
				upstream = (billedMicros * 10000) / int64(10000+h.markupBps)
				markup = billedMicros - upstream
			} else {
				upstream = billedMicros
				markup = 0
			}
		}
		qty := h.units
		if qty <= 0 {
			qty = 1
		}
		rec := billing.Settlement{
			Kind:           billing.KindSpend,
			RequestID:      h.requestID,
			IdempotencyKey: h.holdID,
			OrgID:          h.orgID,
			APIKeyID:       h.keyID,
			BilledMicros:   billedMicros,
			UpstreamMicros: upstream,
			MarkupMicros:   markup,
			MarkupBps:      h.markupBps,
			HoldMicros:     h.holdMicros,
			Provider:       h.serverID,
			Model:          h.toolName,
			CostSource:     "price_card",
			ChargeState:    "priced",
			Product:        "tool",
			Dimension:      mcpExecutionMeterDimension(h.managed),
			Quantity:       fmt.Sprintf("%d", qty),
			Unit:           "call",
			TsMs:           time.Now().UnixMilli(),
		}
		if res, err := h.ledger.Settle(ctx, h.orgID, h.holdID, rec); err != nil {
			h.settleErr = err
			if h.holder != nil {
				h.holder.recordSettlementFailure("settle", "initial")
				h.holder.enqueuePending(pendingMCPSettlement{
					orgID:  h.orgID,
					holdID: h.holdID,
					rec:    rec,
				})
			}
			slog.Error("mcp: failed to settle credit hold; queued for durable retry",
				"org_id", h.orgID,
				"hold_id", h.holdID,
				"request_id", h.requestID,
				"key_id", h.keyID,
				"server_id", h.serverID,
				"tool", h.toolName,
				"billed_micros", billedMicros,
				"hold_micros", h.holdMicros,
				"error", err,
			)
		} else if res.Clamped || res.PlatformLossMicros > 0 {
			if h.holder != nil {
				h.holder.recordClampedLoss(res.PlatformLossMicros)
			}
		}
	})
	return h.settleErr
}

func (h *mcpOrgCreditHold) Void() {
	h.once.Do(func() {
		ctx, cancel := context.WithTimeout(context.Background(), mcpCreditSettleTimeout)
		defer cancel()
		rec := billing.Settlement{
			Kind:           billing.KindVoid,
			RequestID:      h.requestID,
			IdempotencyKey: h.holdID,
			OrgID:          h.orgID,
			APIKeyID:       h.keyID,
			HoldMicros:     h.holdMicros,
			Provider:       h.serverID,
			Model:          h.toolName,
			CostSource:     "price_card",
			TsMs:           time.Now().UnixMilli(),
		}
		if _, err := h.ledger.Void(ctx, h.orgID, h.holdID, rec); err != nil {
			if h.holder != nil {
				h.holder.recordSettlementFailure("void", "initial")
				h.holder.enqueuePending(pendingMCPSettlement{
					orgID:  h.orgID,
					holdID: h.holdID,
					void:   true,
					rec:    rec,
				})
			}
			slog.Error("mcp: failed to void credit hold; queued for durable retry",
				"org_id", h.orgID,
				"hold_id", h.holdID,
				"request_id", h.requestID,
				"key_id", h.keyID,
				"server_id", h.serverID,
				"tool", h.toolName,
				"hold_micros", h.holdMicros,
				"error", err,
			)
		}
	})
}

type mcpSpendGuardHolder struct {
	guard *spendguard.Guard
}

func (h *mcpSpendGuardHolder) Hold(cc *mcp.CallContext, micros int64) (mcp.BudgetHold, *mcp.Denial) {
	orgID := strings.TrimSpace(cc.Principal.OrgID)
	if orgID == "" {
		return mcpNoHold{}, nil
	}
	holdID := cc.ToolCallID
	if holdID == "" {
		holdID = cc.RequestID
	}
	ctx := cc.Context()
	if ctx == nil {
		ctx = context.Background()
	}
	if apiErr := h.guard.Admit(ctx, orgID, cc.Principal.KeyID, micros, holdID); apiErr != nil {
		return nil, apiErrorToMCPDenial(apiErr)
	}
	return &mcpSpendGuardHold{
		guard:  h.guard,
		orgID:  orgID,
		holdID: holdID,
	}, nil
}

type mcpSpendGuardHold struct {
	once   sync.Once
	guard  *spendguard.Guard
	orgID  string
	holdID string
}

func (h *mcpSpendGuardHold) Settle(billedMicros int64) {
	h.once.Do(func() {
		ctx, cancel := context.WithTimeout(context.Background(), mcpCreditSettleTimeout)
		defer cancel()
		h.guard.Settle(ctx, h.orgID, h.holdID, billedMicros)
	})
}

func (h *mcpSpendGuardHold) Void() {
	h.once.Do(func() {
		ctx, cancel := context.WithTimeout(context.Background(), mcpCreditSettleTimeout)
		defer cancel()
		h.guard.Void(ctx, h.orgID, h.holdID)
	})
}

type mcpNoHold struct{}

func (mcpNoHold) Settle(int64) {}
func (mcpNoHold) Void()        {}

func apiErrorToMCPDenial(apiErr *models.APIError) *mcp.Denial {
	if apiErr == nil {
		return nil
	}
	d := &mcp.Denial{
		Type:       apiErr.Type,
		Code:       apiErr.Code,
		Message:    apiErr.Message,
		Metadata:   apiErr.Metadata,
		HTTPStatus: apiErr.Status,
	}
	if pm, ok := apiErr.Metadata.(models.PaymentMeta); ok && pm.RetryAfterSec > 0 {
		d.RetryAfterSec = pm.RetryAfterSec
	}
	return d
}

// configManagedServers exposes operator-configured cfg.MCP.ManagedServers as
// mcp.ManagedServers so tenancy merges fagi.<id> servers into org pools and
// stamps Source=="managed" / Managed==true on their pool entries (Truth F5).
type configManagedServers struct {
	servers []mcp.ClientConfig
}

func newConfigManagedServers(configured map[string]config.ManagedMCPServerConfig) *configManagedServers {
	keys := make([]string, 0, len(configured))
	for k := range configured {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	out := make([]mcp.ClientConfig, 0, len(keys))
	for _, k := range keys {
		mc := configured[k]
		bare := strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(k), "fagi."))
		if bare == "" {
			continue
		}
		serverID := "fagi." + bare
		transport := strings.TrimSpace(mc.Transport)
		if transport == "" {
			transport = "http"
		}
		var authCfg mcp.AuthConfig
		if envName := strings.TrimSpace(mc.CredentialEnv); envName != "" {
			if val := strings.TrimSpace(os.Getenv(envName)); val != "" {
				hdr := strings.TrimSpace(mc.Header)
				if hdr == "" || strings.EqualFold(hdr, "Authorization") {
					authCfg = mcp.AuthConfig{Type: "bearer", Token: val}
				} else {
					authCfg = mcp.AuthConfig{Type: "api_key", Header: hdr, Key: val}
				}
			}
		}
		out = append(out, mcp.ClientConfig{
			ServerID:      serverID,
			URL:           strings.TrimSpace(mc.URL),
			TransportType: transport,
			Era:           strings.TrimSpace(mc.Era),
			Auth:          authCfg,
		})
	}
	return &configManagedServers{servers: out}
}

func (c *configManagedServers) ForOrg(_ string) []mcp.ClientConfig {
	if c == nil || len(c.servers) == 0 {
		return nil
	}
	cp := make([]mcp.ClientConfig, len(c.servers))
	copy(cp, c.servers)
	return cp
}
