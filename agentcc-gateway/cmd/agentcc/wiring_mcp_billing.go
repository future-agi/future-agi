package main

import (
	"context"
	"encoding/json"
	"errors"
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
	quotaplugin "github.com/futureagi/agentcc-gateway/internal/plugins/quota"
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
	d.afterServer(func() error {
		if d.events != nil {
			deps.UsageEvents = d.events
		}
		return nil
	})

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
		var pendingStore mcpPendingQueue
		if d.redis != nil {
			pendingStore = redisstate.NewMCPPendingSettlementStore(d.redis.WithOwnBreaker(), redisKeyPrefix(d.cfg))
		}
		holder := &mcpOrgCreditsHolder{
			ledger:       d.orgLedger,
			holdTTL:      holdTTL,
			grantOnly:    grantOnly,
			retryAfter:   retryAfter,
			pendingStore: pendingStore,
		}
		deps.Credits = holder
		d.mcpCreditsDrain = func(ctx context.Context) (int, int) {
			before := holder.PendingCount()
			remaining := holder.FlushPending(ctx)
			return before, remaining
		}
		d.afterServer(func() error {
			holder.setMetrics(d.metrics)
			holder.setContext(d.ctx)
			if holder.pendingStore != nil {
				holder.startPendingReplay(d.ctx)
			}
			return nil
		})
	}

	if d.spendGuard != nil {
		deps.SpendGuard = &mcpSpendGuardHolder{guard: d.spendGuard}
	}
	if d.quota != nil && d.cfg != nil && d.cfg.Redis.QuotaURL != "" {
		deps.SpendPause = mcpSpendPause(d.quota, time.Now)
	}

	return nil
}

const (
	metricMCPCreditSettlementFailures   = "agentcc_mcp_credit_settlement_failures_total"
	metricMCPCreditSettlementDeadLetter = "agentcc_mcp_credit_settlement_dead_letter_total"
	metricMCPCreditSettlementCorrupt    = "agentcc_mcp_credit_settlement_corrupt_total"
	metricMCPCreditClamped              = "agentcc_mcp_credit_clamped_total"
	metricMCPPlatformLossMicros         = "agentcc_mcp_platform_loss_micros_total"
)

const (
	defaultMCPSettlementMaxAttempts = 12
	// Strictly under billing.SettledMarkerTTL (7d) so a lost-reply settle can
	// never be replayed after its settled marker expires.
	defaultMCPSettlementMaxAge        = 24 * time.Hour
	mcpSettledMarkerAgeGuard          = 24 * time.Hour
	defaultMCPSettlementBackoffBase   = 2 * time.Second
	defaultMCPSettlementBackoffMax    = 5 * time.Minute
	defaultMCPSettlementSweepInterval = 30 * time.Second
	maxInMemoryDeadLetters            = 1024
)

type mcpPendingQueue interface {
	Save(ctx context.Context, field string, payload []byte) error
	Len(ctx context.Context) (int64, error)
	All(ctx context.Context) (map[string]string, error)
	Delete(ctx context.Context, field string) error
	DeadLetter(ctx context.Context, field string, payload []byte) error
}

type pendingMCPSettlement struct {
	orgID       string
	holdID      string
	void        bool
	rec         billing.Settlement
	attempts    int
	firstSeenAt time.Time
	nextRetryAt time.Time
	lastError   string
}

type durableMCPSettlement struct {
	OrgID         string             `json:"org_id"`
	HoldID        string             `json:"hold_id"`
	Void          bool               `json:"void,omitempty"`
	Rec           billing.Settlement `json:"rec"`
	Attempts      int                `json:"attempts,omitempty"`
	FirstSeenAtMs int64              `json:"first_seen_at_ms,omitempty"`
	NextRetryAtMs int64              `json:"next_retry_at_ms,omitempty"`
	LastError     string             `json:"last_error,omitempty"`
}

type deadLetterMCPSettlement struct {
	OrgID            string             `json:"org_id"`
	HoldID           string             `json:"hold_id"`
	Void             bool               `json:"void,omitempty"`
	Rec              billing.Settlement `json:"rec"`
	Attempts         int                `json:"attempts"`
	FirstSeenAtMs    int64              `json:"first_seen_at_ms,omitempty"`
	DeadLetteredAtMs int64              `json:"dead_lettered_at_ms"`
	Reason           string             `json:"reason"`
	LastError        string             `json:"last_error,omitempty"`
}

type mcpOrgCreditsHolder struct {
	ledger       *creditsplugin.OrgLedger
	holdTTL      time.Duration
	grantOnly    bool
	retryAfter   int
	pendingStore mcpPendingQueue

	ctxMu sync.RWMutex
	ctx   context.Context

	metricsMu sync.RWMutex
	metrics   *metrics.Registry

	flushMu          sync.Mutex
	pendingMu        sync.Mutex
	pending          []pendingMCPSettlement
	deadLetters      []deadLetterMCPSettlement
	retryActive      bool
	sweepActive      bool
	retryInterval    time.Duration
	sweepInterval    time.Duration
	retryBackoffBase time.Duration
	retryBackoffMax  time.Duration
	maxRetryAttempts int
	maxRetryAge      time.Duration
	nowFn            func() time.Time
}

func (h *mcpOrgCreditsHolder) setContext(ctx context.Context) {
	if h == nil {
		return
	}
	h.ctxMu.Lock()
	h.ctx = ctx
	h.ctxMu.Unlock()
}

func (h *mcpOrgCreditsHolder) baseContext() context.Context {
	if h == nil {
		return context.Background()
	}
	h.ctxMu.RLock()
	ctx := h.ctx
	h.ctxMu.RUnlock()
	if ctx == nil {
		return context.Background()
	}
	return ctx
}

func (h *mcpOrgCreditsHolder) now() time.Time {
	if h != nil && h.nowFn != nil {
		return h.nowFn()
	}
	return time.Now()
}

func (h *mcpOrgCreditsHolder) effectiveMaxAttempts() int {
	if h != nil && h.maxRetryAttempts > 0 {
		return h.maxRetryAttempts
	}
	return defaultMCPSettlementMaxAttempts
}

func (h *mcpOrgCreditsHolder) effectiveMaxAge() time.Duration {
	limit := billing.SettledMarkerTTL - mcpSettledMarkerAgeGuard
	if h != nil && h.maxRetryAge > 0 {
		if h.maxRetryAge < limit {
			return h.maxRetryAge
		}
		return limit
	}
	return defaultMCPSettlementMaxAge
}

func (h *mcpOrgCreditsHolder) effectiveBackoffBase() time.Duration {
	if h != nil && h.retryBackoffBase > 0 {
		return h.retryBackoffBase
	}
	return defaultMCPSettlementBackoffBase
}

func (h *mcpOrgCreditsHolder) effectiveBackoffMax() time.Duration {
	base := h.effectiveBackoffBase()
	if h != nil && h.retryBackoffMax > 0 {
		if h.retryBackoffMax < base {
			return base
		}
		return h.retryBackoffMax
	}
	if defaultMCPSettlementBackoffMax < base {
		return base
	}
	return defaultMCPSettlementBackoffMax
}

func (h *mcpOrgCreditsHolder) effectiveSweepInterval() time.Duration {
	if h != nil && h.sweepInterval > 0 {
		return h.sweepInterval
	}
	return defaultMCPSettlementSweepInterval
}

func (h *mcpOrgCreditsHolder) backoffForAttempt(attempt int) time.Duration {
	if attempt <= 0 {
		return 0
	}
	base := h.effectiveBackoffBase()
	maxD := h.effectiveBackoffMax()
	d := base
	for i := 1; i < attempt; i++ {
		if d >= maxD/2 {
			return maxD
		}
		d *= 2
	}
	if d > maxD {
		return maxD
	}
	return d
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

func itemOp(isVoid bool) string {
	if isVoid {
		return "void"
	}
	return "settle"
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

func (h *mcpOrgCreditsHolder) recordDeadLetter(op, reason string) {
	if reg := h.metricsRegistry(); reg != nil {
		reg.CounterInc(
			metricMCPCreditSettlementDeadLetter,
			"Total MCP managed credit settlements moved to dead-letter after exceeding retry bounds",
			map[string]string{"op": op, "reason": reason},
		)
	}
}

func (h *mcpOrgCreditsHolder) recordCorruptPending() {
	if reg := h.metricsRegistry(); reg != nil {
		reg.CounterInc(
			metricMCPCreditSettlementCorrupt,
			"Total corrupt durable MCP pending settlement entries quarantined",
			nil,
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
	return h.savePendingRedisField(ctx, pendingSettlementField(item.orgID, item.holdID), item)
}

func (h *mcpOrgCreditsHolder) savePendingRedisField(ctx context.Context, field string, item pendingMCPSettlement) bool {
	if h.pendingStore == nil {
		return false
	}
	var firstSeenMs int64
	if !item.firstSeenAt.IsZero() {
		firstSeenMs = item.firstSeenAt.UnixMilli()
	}
	var nextRetryMs int64
	if !item.nextRetryAt.IsZero() {
		nextRetryMs = item.nextRetryAt.UnixMilli()
	}
	raw, err := json.Marshal(durableMCPSettlement{
		OrgID:         item.orgID,
		HoldID:        item.holdID,
		Void:          item.void,
		Rec:           item.rec,
		Attempts:      item.attempts,
		FirstSeenAtMs: firstSeenMs,
		NextRetryAtMs: nextRetryMs,
		LastError:     item.lastError,
	})
	if err != nil {
		return false
	}
	opCtx, cancel := context.WithTimeout(ctx, mcpCreditSettleTimeout)
	defer cancel()
	return h.pendingStore.Save(opCtx, field, raw) == nil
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

func (h *mcpOrgCreditsHolder) ensureSweepLoop(baseCtx context.Context) {
	h.pendingMu.Lock()
	if h.sweepActive || h.pendingStore == nil {
		h.pendingMu.Unlock()
		return
	}
	h.sweepActive = true
	interval := h.effectiveSweepInterval()
	h.pendingMu.Unlock()
	go h.sweepLoop(baseCtx, interval)
}

func (h *mcpOrgCreditsHolder) enqueuePending(item pendingMCPSettlement) {
	if item.firstSeenAt.IsZero() {
		item.firstSeenAt = h.now()
	}
	persisted := false
	if h.pendingStore != nil {
		// Detach cancellation from baseCtx so shutdown-drain settle/void failures
		// still persist to Redis after syncCancelBg() fires before srv.Shutdown.
		persisted = h.savePendingRedis(context.WithoutCancel(h.baseContext()), item)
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
	if h == nil {
		return
	}
	if ctx != nil {
		h.setContext(ctx)
	}
	if h.pendingStore == nil {
		return
	}
	baseCtx := h.baseContext()
	h.ensureSweepLoop(baseCtx)

	count, unknown := h.pendingStatus(baseCtx)
	if !unknown && count == 0 {
		return
	}
	flushCtx, cancel := context.WithTimeout(baseCtx, mcpCreditSettleTimeout)
	remaining, flushUnknown := h.flushPending(flushCtx)
	cancel()
	if flushUnknown || remaining > 0 {
		h.pendingMu.Lock()
		startLoop, interval := h.ensureRetryLoopLocked()
		h.pendingMu.Unlock()
		if startLoop {
			go h.retryLoop(interval)
		}
	}
}

func (h *mcpOrgCreditsHolder) sweepLoop(baseCtx context.Context, interval time.Duration) {
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-baseCtx.Done():
			h.pendingMu.Lock()
			h.sweepActive = false
			h.pendingMu.Unlock()
			return
		case <-ticker.C:
			h.pendingMu.Lock()
			retryRunning := h.retryActive
			h.pendingMu.Unlock()
			if retryRunning {
				continue
			}
			checkCtx, cancel := context.WithTimeout(baseCtx, mcpCreditSettleTimeout)
			count, unknown := h.pendingStatus(checkCtx)
			cancel()
			if !unknown && count == 0 {
				continue
			}
			flushCtx, fCancel := context.WithTimeout(baseCtx, mcpCreditSettleTimeout)
			remaining, flushUnknown := h.flushPending(flushCtx)
			fCancel()
			if flushUnknown || remaining > 0 {
				h.pendingMu.Lock()
				startLoop, rInterval := h.ensureRetryLoopLocked()
				h.pendingMu.Unlock()
				if startLoop {
					go h.retryLoop(rInterval)
				}
			}
		}
	}
}

func (h *mcpOrgCreditsHolder) retryLoop(interval time.Duration) {
	baseCtx := h.baseContext()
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
			remaining, storeUnknown := h.flushPending(ctx)
			cancel()
			if !storeUnknown && remaining == 0 {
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

func (h *mcpOrgCreditsHolder) pendingStatus(ctx context.Context) (count int, unknown bool) {
	h.pendingMu.Lock()
	memCount := len(h.pending)
	h.pendingMu.Unlock()

	if h.pendingStore == nil {
		return memCount, false
	}
	if ctx == nil {
		ctx = context.Background()
	}
	opCtx, cancel := context.WithTimeout(ctx, mcpCreditSettleTimeout)
	defer cancel()
	n, err := h.pendingStore.Len(opCtx)
	if err != nil {
		return memCount, true
	}
	return memCount + int(n), false
}

// PendingCount returns how many MCP settlements are queued awaiting ledger recovery,
// or -1 when a configured durable pending store is currently unreadable.
func (h *mcpOrgCreditsHolder) PendingCount() int {
	count, unknown := h.pendingStatus(h.baseContext())
	if unknown {
		return -1
	}
	return count
}

func (h *mcpOrgCreditsHolder) replayItem(ctx context.Context, item pendingMCPSettlement) (billing.SettleResult, error) {
	if item.void {
		return h.ledger.Void(ctx, item.orgID, item.holdID, item.rec)
	}
	return h.ledger.Settle(ctx, item.orgID, item.holdID, item.rec)
}

type pendingProcessOutcome uint8

const (
	pendingOutcomeReplayed pendingProcessOutcome = iota
	pendingOutcomeDeadLettered
	pendingOutcomeKeep
)

func isTransientUnavailableErr(err error) bool {
	return errors.Is(err, billing.ErrUnavailable) ||
		errors.Is(err, redisstate.ErrCircuitOpen) ||
		errors.Is(err, context.DeadlineExceeded) ||
		errors.Is(err, context.Canceled)
}

func (h *mcpOrgCreditsHolder) ageExceeded(item pendingMCPSettlement, now time.Time) bool {
	return !item.firstSeenAt.IsZero() && now.Sub(item.firstSeenAt) >= h.effectiveMaxAge()
}

func (h *mcpOrgCreditsHolder) boundExceededReason(item pendingMCPSettlement, now time.Time) string {
	if h.ageExceeded(item, now) {
		return "max_age"
	}
	if item.attempts >= h.effectiveMaxAttempts() {
		return "max_attempts"
	}
	return ""
}

func (h *mcpOrgCreditsHolder) deadLetterItem(ctx context.Context, field string, item pendingMCPSettlement, reason string, now time.Time) bool {
	op := itemOp(item.void)
	var firstSeenMs int64
	if !item.firstSeenAt.IsZero() {
		firstSeenMs = item.firstSeenAt.UnixMilli()
	}
	dl := deadLetterMCPSettlement{
		OrgID:            item.orgID,
		HoldID:           item.holdID,
		Void:             item.void,
		Rec:              item.rec,
		Attempts:         item.attempts,
		FirstSeenAtMs:    firstSeenMs,
		DeadLetteredAtMs: now.UnixMilli(),
		Reason:           reason,
		LastError:        item.lastError,
	}
	if h.pendingStore != nil {
		raw, err := json.Marshal(dl)
		if err != nil {
			slog.Error("mcp: failed to marshal dead-letter settlement",
				"org_id", item.orgID, "hold_id", item.holdID, "op", op, "reason", reason, "error", err)
			return false
		}
		opCtx, cancel := context.WithTimeout(ctx, mcpCreditSettleTimeout)
		err = h.pendingStore.DeadLetter(opCtx, field, raw)
		cancel()
		if err != nil {
			slog.Error("mcp: failed to persist dead-letter settlement to Redis",
				"org_id", item.orgID, "hold_id", item.holdID, "op", op, "reason", reason, "error", err)
			return false
		}
		delCtx, delCancel := context.WithTimeout(ctx, mcpCreditSettleTimeout)
		if delErr := h.pendingStore.Delete(delCtx, field); delErr != nil {
			slog.Warn("mcp: failed to remove dead-lettered entry from pending hash",
				"org_id", item.orgID, "hold_id", item.holdID, "error", delErr)
		}
		delCancel()
	} else {
		h.pendingMu.Lock()
		if len(h.deadLetters) >= maxInMemoryDeadLetters {
			h.deadLetters = append(h.deadLetters[1:], dl)
		} else {
			h.deadLetters = append(h.deadLetters, dl)
		}
		h.pendingMu.Unlock()
	}
	h.recordDeadLetter(op, reason)
	slog.Error("mcp: moved bounded settlement retry to dead-letter",
		"org_id", item.orgID,
		"hold_id", item.holdID,
		"op", op,
		"reason", reason,
		"attempts", item.attempts,
		"first_seen_at_ms", dl.FirstSeenAtMs,
		"last_error", item.lastError,
	)
	return true
}

func (h *mcpOrgCreditsHolder) quarantineCorruptEntry(ctx context.Context, field, raw string, reason error, now time.Time) {
	slog.Error("mcp: quarantining corrupt durable settlement entry", "field", field, "error", reason)
	h.recordCorruptPending()
	if h.pendingStore == nil {
		return
	}
	envelope, err := json.Marshal(struct {
		Corrupt          bool   `json:"corrupt"`
		Raw              string `json:"raw"`
		Error            string `json:"error"`
		DeadLetteredAtMs int64  `json:"dead_lettered_at_ms"`
	}{
		Corrupt:          true,
		Raw:              raw,
		Error:            reason.Error(),
		DeadLetteredAtMs: now.UnixMilli(),
	})
	if err == nil {
		dlCtx, cancel := context.WithTimeout(ctx, mcpCreditSettleTimeout)
		dlErr := h.pendingStore.DeadLetter(dlCtx, field, envelope)
		cancel()
		if dlErr != nil {
			slog.Warn("mcp: failed to copy corrupt durable settlement to dead-letter", "field", field, "error", dlErr)
			return
		}
	}
	delCtx, delCancel := context.WithTimeout(ctx, mcpCreditSettleTimeout)
	if delErr := h.pendingStore.Delete(delCtx, field); delErr != nil {
		slog.Warn("mcp: failed to delete corrupt durable settlement from pending hash", "field", field, "error", delErr)
	}
	delCancel()
}

func (h *mcpOrgCreditsHolder) processPendingItem(ctx context.Context, field string, item pendingMCPSettlement, now time.Time) (pendingProcessOutcome, pendingMCPSettlement) {
	// Always enforce the age bound before replaying so a lost-reply settle can
	// never replay past billing.SettledMarkerTTL. Allow at least one replay try
	// for max_attempts entries so an outage recovery still settles cleanly.
	if h.ageExceeded(item, now) {
		if h.deadLetterItem(ctx, field, item, "max_age", now) {
			return pendingOutcomeDeadLettered, item
		}
		return pendingOutcomeKeep, item
	}
	if !item.nextRetryAt.IsZero() && now.Before(item.nextRetryAt) {
		return pendingOutcomeKeep, item
	}
	res, err := h.replayItem(ctx, item)
	if err == nil {
		if !item.void && (res.Clamped || res.PlatformLossMicros > 0) {
			h.recordClampedLoss(res.PlatformLossMicros)
		}
		return pendingOutcomeReplayed, item
	}
	op := itemOp(item.void)
	h.recordSettlementFailure(op, "retry")
	// Transient unavailability (circuit open, Redis down, context deadline) is
	// bounded by the 24h age cap rather than spending retry attempts.
	if !isTransientUnavailableErr(err) {
		item.attempts++
	}
	item.lastError = err.Error()
	if reason := h.boundExceededReason(item, now); reason != "" {
		if h.deadLetterItem(ctx, field, item, reason, now) {
			return pendingOutcomeDeadLettered, item
		}
		return pendingOutcomeKeep, item
	}
	backoffAttempt := item.attempts
	if backoffAttempt <= 0 {
		backoffAttempt = 1
	}
	item.nextRetryAt = now.Add(h.backoffForAttempt(backoffAttempt))
	return pendingOutcomeKeep, item
}

// FlushPending attempts to durably commit every eligible queued settlement/void
// to the ledger and returns the number of items still pending, or -1 if the
// durable pending store is unreadable.
func (h *mcpOrgCreditsHolder) FlushPending(ctx context.Context) int {
	remaining, unknown := h.flushPending(ctx)
	if unknown {
		return -1
	}
	return remaining
}

func (h *mcpOrgCreditsHolder) flushPending(ctx context.Context) (int, bool) {
	if ctx == nil {
		ctx = context.Background()
	}
	h.flushMu.Lock()
	defer h.flushMu.Unlock()

	h.pendingMu.Lock()
	batch := append([]pendingMCPSettlement(nil), h.pending...)
	h.pending = nil
	h.pendingMu.Unlock()

	now := h.now()
	promoted := make(map[string]struct{}, len(batch))
	var failedMem []pendingMCPSettlement

	for _, item := range batch {
		if item.firstSeenAt.IsZero() {
			item.firstSeenAt = now
		}
		field := pendingSettlementField(item.orgID, item.holdID)
		outcome, updated := h.processPendingItem(ctx, field, item, now)
		if outcome != pendingOutcomeKeep {
			continue
		}
		// Promote to Redis if Redis has recovered while the ledger is still failing.
		// Skip re-processing promoted entries in the Redis pass of this same tick.
		if h.savePendingRedisField(ctx, field, updated) {
			promoted[field] = struct{}{}
		} else {
			failedMem = append(failedMem, updated)
		}
	}
	if len(failedMem) > 0 {
		h.pendingMu.Lock()
		h.pending = append(failedMem, h.pending...)
		h.pendingMu.Unlock()
	}

	allErr := false
	if h.pendingStore != nil {
		entries, err := h.pendingStore.All(ctx)
		if err != nil {
			allErr = true
			slog.Warn("mcp: failed to read durable pending settlements", "error", err)
		} else if len(entries) > 0 {
			fields := make([]string, 0, len(entries))
			for f := range entries {
				fields = append(fields, f)
			}
			sort.Strings(fields)
			for _, field := range fields {
				if _, justPromoted := promoted[field]; justPromoted {
					continue
				}
				var rec durableMCPSettlement
				if err := json.Unmarshal([]byte(entries[field]), &rec); err != nil {
					h.quarantineCorruptEntry(ctx, field, entries[field], err, now)
					continue
				}
				if rec.OrgID == "" || rec.HoldID == "" {
					h.quarantineCorruptEntry(ctx, field, entries[field], fmt.Errorf("missing org_id or hold_id"), now)
					continue
				}
				firstSeen := time.UnixMilli(rec.FirstSeenAtMs)
				if rec.FirstSeenAtMs <= 0 {
					if rec.Rec.TsMs > 0 {
						firstSeen = time.UnixMilli(rec.Rec.TsMs)
					} else {
						firstSeen = now
					}
				}
				var nextRetry time.Time
				if rec.NextRetryAtMs > 0 {
					nextRetry = time.UnixMilli(rec.NextRetryAtMs)
				}
				item := pendingMCPSettlement{
					orgID:       rec.OrgID,
					holdID:      rec.HoldID,
					void:        rec.Void,
					rec:         rec.Rec,
					attempts:    rec.Attempts,
					firstSeenAt: firstSeen,
					nextRetryAt: nextRetry,
					lastError:   rec.LastError,
				}
				outcome, updated := h.processPendingItem(ctx, field, item, now)
				switch outcome {
				case pendingOutcomeReplayed:
					if delErr := h.pendingStore.Delete(ctx, field); delErr != nil {
						slog.Warn("mcp: failed to clear replayed durable settlement", "hold_id", item.holdID, "error", delErr)
					}
				case pendingOutcomeDeadLettered:
					// Already copied to dead-letter and deleted from pending hash.
				case pendingOutcomeKeep:
					if updated.attempts != item.attempts ||
						!updated.firstSeenAt.Equal(firstSeen) ||
						!updated.nextRetryAt.Equal(item.nextRetryAt) ||
						updated.lastError != item.lastError ||
						rec.FirstSeenAtMs <= 0 {
						if !h.savePendingRedisField(ctx, field, updated) {
							slog.Warn("mcp: failed to persist updated retry metadata for pending settlement", "hold_id", item.holdID)
						}
					}
				}
			}
		}
	}

	remaining, statusUnknown := h.pendingStatus(ctx)
	return remaining, allErr || statusUnknown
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

// lastPaused holds the organizations whose total spend was paused when that was
// last read, each with the month of that reading: a monthly limit ends with it.
type lastPaused struct {
	mu     sync.Mutex
	months map[string]string
}

func (l *lastPaused) set(orgID string, paused bool, now time.Time) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if !paused {
		delete(l.months, orgID)
		return
	}
	if l.months == nil {
		l.months = map[string]string{}
	}
	l.months[orgID] = now.UTC().Format("2006-01")
}

func (l *lastPaused) has(orgID string, now time.Time) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.months[orgID] == now.UTC().Format("2006-01")
}

// mcpSpendPause refuses a tool call on a server that is not managed while the
// platform has paused everything its organization spends. The refusal has the
// code of a managed call's, and the text of a model call's, which names the
// limit that was reached. While the pause cannot be read, only an organization
// that was paused before is refused: the others may have no limit at all, and
// these calls are to their own servers.
func mcpSpendPause(quota *quotaplugin.Plugin, now func() time.Time) func(*mcp.CallContext) *mcp.Denial {
	last := &lastPaused{}
	return func(cc *mcp.CallContext) *mcp.Denial {
		orgID := strings.TrimSpace(cc.Principal.OrgID)
		if orgID == "" {
			return nil
		}
		paused, err := quota.TotalSpendPaused(context.WithoutCancel(cc.Context()), orgID)
		if err != nil {
			refused := last.has(orgID, now())
			slog.Warn("mcp: spend pause not read", "org_id", orgID, "tool_call_refused", refused, "error", err)
			if !refused {
				return nil
			}
			return &mcp.Denial{
				Type:          models.ErrTypeServer,
				Code:          "managed_billing_unavailable",
				Message:       quotaplugin.StateUnavailableMessage,
				Metadata:      models.PaymentMeta{Reason: models.ReasonRedisUnavailable},
				RetryAfterSec: 1,
				HTTPStatus:    http.StatusServiceUnavailable,
			}
		}
		last.set(orgID, paused, now())
		if !paused {
			return nil
		}
		d := apiErrorToMCPDenial(spendguard.ErrBudgetPaused())
		d.Message = quotaplugin.TotalSpendPausedMessage
		return d
	}
}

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
