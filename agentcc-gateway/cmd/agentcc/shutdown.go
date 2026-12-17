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
)

// resolveShutdownDrainTimeout determines the bounded deadline for draining
// buffered in-memory state after HTTP listeners stop accepting new requests.
func resolveShutdownDrainTimeout(cfg *config.Config) time.Duration {
	if raw := strings.TrimSpace(os.Getenv(envShutdownDrainTimeout)); raw != "" {
		if d, err := time.ParseDuration(raw); err == nil && d > 0 {
			return d
		}
		slog.Warn("ignoring invalid shutdown drain timeout env", "env", envShutdownDrainTimeout)
	}
	if cfg != nil && cfg.Server.ShutdownTimeout > 0 && cfg.Server.ShutdownTimeout < defaultShutdownDrainTimeout {
		return cfg.Server.ShutdownTimeout
	}
	return defaultShutdownDrainTimeout
}

type shutdownDrainTargets struct {
	stopServer      func(context.Context) error
	drainCredits    func(context.Context) creditsplugin.DrainSummary
	drainMCPCredits func(context.Context) (before, remaining int)
	closeLogging    func(context.Context)
	droppedLogs     func() int64
	closeAudit      func()
	closeOTel       func()
	closeRedis      func()
}

type shutdownDrainSummary struct {
	ServerErr           error
	Credits             creditsplugin.DrainSummary
	MCPPendingBefore    int
	MCPPendingRemaining int
	LogsDropped         int64
	AuditTimedOut       bool
	OTelTimedOut        bool
	TimedOut            bool
	Duration            time.Duration
}

// runBoundedCall invokes fn and waits for it to return or ctx to expire so a
// stalled sink cannot block pod termination past the drain deadline.
func runBoundedCall(ctx context.Context, fn func()) bool {
	if fn == nil {
		return false
	}
	if ctx != nil && ctx.Err() != nil {
		return true
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		fn()
	}()
	if ctx == nil {
		<-done
		return false
	}
	select {
	case <-done:
		return false
	case <-ctx.Done():
		return true
	}
}

// executeGracefulShutdown stops accepting new requests, drains in-memory
// buffered credit/metering/log/telemetry state within drainCtx before closing
// Redis, and logs a secret-free summary of drained and remaining counts.
func executeGracefulShutdown(serverCtx, drainCtx context.Context, t shutdownDrainTargets) shutdownDrainSummary {
	start := time.Now()
	var summary shutdownDrainSummary

	if t.stopServer != nil {
		if err := t.stopServer(serverCtx); err != nil {
			summary.ServerErr = err
			slog.Error("shutdown error", "error", err)
		}
	}

	// Flush Redis-backed in-memory buffers while the Redis client is still open.
	if t.drainCredits != nil {
		summary.Credits = t.drainCredits(drainCtx)
	}
	if t.drainMCPCredits != nil {
		if drainCtx == nil || drainCtx.Err() == nil {
			summary.MCPPendingBefore, summary.MCPPendingRemaining = t.drainMCPCredits(drainCtx)
		} else {
			summary.TimedOut = true
		}
	}
	if t.closeLogging != nil {
		t.closeLogging(drainCtx)
	}
	if t.droppedLogs != nil {
		summary.LogsDropped = t.droppedLogs()
	}

	summary.AuditTimedOut = runBoundedCall(drainCtx, t.closeAudit)
	summary.OTelTimedOut = runBoundedCall(drainCtx, t.closeOTel)

	if t.closeRedis != nil {
		t.closeRedis()
	}

	if summary.Credits.TimedOut || summary.AuditTimedOut || summary.OTelTimedOut || (drainCtx != nil && drainCtx.Err() != nil) {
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
		"audit_timed_out", summary.AuditTimedOut,
		"otel_timed_out", summary.OTelTimedOut,
	)

	return summary
}
