package main

import (
	"context"
	"log/slog"
	"os"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
)

const (
	// envShutdownDrainTimeout overrides the bounded deadline used to flush
	// in-memory metering, credit, and telemetry buffers during graceful pod
	// replacement.
	envShutdownDrainTimeout = "AGENTCC_SHUTDOWN_DRAIN_TIMEOUT"
	// defaultShutdownDrainTimeout fits comfortably within typical Kubernetes
	// terminationGracePeriodSeconds while giving buffers time to flush cleanly.
	defaultShutdownDrainTimeout = 20 * time.Second
	// minShutdownDrainTimeout preserves the 4s post-shutdown request-log flush
	// guarantee even when server.shutdown_timeout (or the env override) is lower.
	minShutdownDrainTimeout = 4 * time.Second
	// defaultCloserFallbackTimeout bounds audit and OTel Close calls when the
	// shared drain budget has already been exhausted so closers still execute
	// without hanging pod termination.
	defaultCloserFallbackTimeout = 2 * time.Second
)

// resolveShutdownDrainTimeout determines the bounded deadline for draining
// buffered in-memory state after HTTP listeners stop accepting new requests.
// It never returns less than minShutdownDrainTimeout (4s).
func resolveShutdownDrainTimeout(cfg *config.Config) time.Duration {
	if raw := strings.TrimSpace(os.Getenv(envShutdownDrainTimeout)); raw != "" {
		if d, err := time.ParseDuration(raw); err == nil && d > 0 {
			if d < minShutdownDrainTimeout {
				return minShutdownDrainTimeout
			}
			return d
		}
		slog.Warn("ignoring invalid shutdown drain timeout env", "env", envShutdownDrainTimeout)
	}
	if cfg != nil && cfg.Server.ShutdownTimeout > 0 && cfg.Server.ShutdownTimeout < defaultShutdownDrainTimeout {
		if cfg.Server.ShutdownTimeout < minShutdownDrainTimeout {
			return minShutdownDrainTimeout
		}
		return cfg.Server.ShutdownTimeout
	}
	return defaultShutdownDrainTimeout
}

type shutdownDrainTargets struct {
	stopServer                 func(context.Context) error
	drainCredits               func(context.Context) creditsplugin.DrainSummary
	drainMCPCredits            func(context.Context) (before, remaining int)
	drainCapabilitySettlements func(context.Context) (before, remaining int)
	closeLogging               func(context.Context)
	droppedLogs                func() int64
	closeAlerts                func(context.Context) (unsent int)
	closeAudit                 func()
	closeOTel                  func()
	closeRedis                 func()
}

type shutdownDrainSummary struct {
	ServerErr                  error
	Credits                    creditsplugin.DrainSummary
	MCPPendingBefore           int
	MCPPendingRemaining        int
	CapabilityPendingBefore    int
	CapabilityPendingRemaining int
	LogsDropped                int64
	AlertsUnsent               int
	AuditTimedOut              bool
	OTelTimedOut               bool
	TimedOut                   bool
	Duration                   time.Duration
}

// remainingDeadline returns how much time remains on ctx, or 0 if ctx is nil,
// already done, or has no deadline.
func remainingDeadline(ctx context.Context) time.Duration {
	if ctx == nil || ctx.Err() != nil {
		return 0
	}
	deadline, ok := ctx.Deadline()
	if !ok {
		return 0
	}
	rem := time.Until(deadline)
	if rem < 0 {
		return 0
	}
	return rem
}

// runBoundedCall always invokes fn bounded by ctx, falling back to a fresh
// bounded timeout of fallback when ctx is nil, has no deadline, has already
// expired, or has less than fallback remaining. This ensures audit and OTel
// closers always run without blocking pod termination indefinitely.
func runBoundedCall(ctx context.Context, fallback time.Duration, fn func()) bool {
	if fn == nil {
		return false
	}
	if fallback <= 0 {
		fallback = defaultCloserFallbackTimeout
	}
	callCtx := ctx
	var cancel context.CancelFunc
	if callCtx == nil || callCtx.Err() != nil || remainingDeadline(callCtx) < fallback {
		callCtx, cancel = context.WithTimeout(context.Background(), fallback)
		defer cancel()
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		fn()
	}()
	select {
	case <-done:
		return false
	case <-callCtx.Done():
		return true
	}
}

// executeGracefulShutdown stops accepting new requests, then starts a fresh
// drainTimeout window to flush buffered credit, metering, log, and telemetry
// state before closing Redis, and logs a secret-free summary.
func executeGracefulShutdown(serverCtx context.Context, drainTimeout time.Duration, t shutdownDrainTargets) shutdownDrainSummary {
	start := time.Now()
	var summary shutdownDrainSummary

	if t.stopServer != nil {
		if err := t.stopServer(serverCtx); err != nil {
			summary.ServerErr = err
			slog.Error("shutdown error", "error", err)
		}
	}

	// Start the post-shutdown drain deadline AFTER stopServer returns so slow
	// or timed-out in-flight requests never starve buffered flushes.
	if drainTimeout <= 0 {
		drainTimeout = defaultShutdownDrainTimeout
	}
	drainCtx, drainCancel := context.WithTimeout(context.Background(), drainTimeout)
	defer drainCancel()

	// Flush Redis-backed in-memory buffers while the Redis client is still open.
	if t.drainCredits != nil {
		summary.Credits = t.drainCredits(drainCtx)
	}
	if t.drainMCPCredits != nil {
		if drainCtx.Err() == nil {
			summary.MCPPendingBefore, summary.MCPPendingRemaining = t.drainMCPCredits(drainCtx)
		} else {
			summary.TimedOut = true
		}
	}
	if t.drainCapabilitySettlements != nil {
		if drainCtx.Err() == nil {
			summary.CapabilityPendingBefore, summary.CapabilityPendingRemaining = t.drainCapabilitySettlements(drainCtx)
		} else {
			summary.TimedOut = true
		}
	}
	if t.closeLogging != nil {
		logCtx := drainCtx
		var logCancel context.CancelFunc
		logMin := minShutdownDrainTimeout
		if drainTimeout < logMin {
			logMin = drainTimeout
		}
		if remainingDeadline(drainCtx) < logMin {
			logCtx, logCancel = context.WithTimeout(context.Background(), logMin)
			defer logCancel()
		}
		t.closeLogging(logCtx)
	}
	if t.droppedLogs != nil {
		summary.LogsDropped = t.droppedLogs()
	}

	closerFallback := defaultCloserFallbackTimeout
	if drainTimeout < closerFallback {
		closerFallback = drainTimeout
	}
	summary.AuditTimedOut = runBoundedCall(drainCtx, closerFallback, t.closeAudit)
	summary.OTelTimedOut = runBoundedCall(drainCtx, closerFallback, t.closeOTel)
	// Last: alerts were being sent all this time, and a slow webhook must not
	// use up the window of the audit log and the traces.
	if t.closeAlerts != nil {
		summary.AlertsUnsent = t.closeAlerts(drainCtx)
	}

	if t.closeRedis != nil {
		t.closeRedis()
	}

	if summary.Credits.TimedOut || summary.AuditTimedOut || summary.OTelTimedOut || drainCtx.Err() != nil {
		summary.TimedOut = true
	}
	summary.Duration = time.Since(start)

	slog.Info("graceful shutdown drain complete",
		"duration_ms", summary.Duration.Milliseconds(),
		"timed_out", summary.TimedOut,
		"credits_keys_attempted", summary.Credits.KeysAttempted,
		"credits_unrecorded_flushed", summary.Credits.UnrecordedFlushed,
		"credits_unrecorded_remaining", summary.Credits.UnrecordedRemaining,
		"credits_ttl_releases_flushed", summary.Credits.PendingTTLReleasesFlushed,
		"credits_ttl_releases_remaining", summary.Credits.PendingTTLReleasesRemaining,
		"credits_ttl_settles_flushed", summary.Credits.PendingTTLSettlesFlushed,
		"credits_ttl_settles_remaining", summary.Credits.PendingTTLSettlesRemaining,
		"mcp_pending_before", summary.MCPPendingBefore,
		"mcp_pending_remaining", summary.MCPPendingRemaining,
		"logs_dropped", summary.LogsDropped,
		"alerts_unsent", summary.AlertsUnsent,
		"audit_timed_out", summary.AuditTimedOut,
		"otel_timed_out", summary.OTelTimedOut,
	)

	return summary
}
