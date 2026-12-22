package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	loggingplugin "github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestResolveShutdownDrainTimeout(t *testing.T) {
	t.Setenv(envShutdownDrainTimeout, "")
	cfg := config.DefaultConfig()
	if got := resolveShutdownDrainTimeout(cfg); got != defaultShutdownDrainTimeout {
		t.Fatalf("default drain timeout = %v, want %v", got, defaultShutdownDrainTimeout)
	}

	t.Setenv(envShutdownDrainTimeout, "17s")
	if got := resolveShutdownDrainTimeout(cfg); got != 17*time.Second {
		t.Fatalf("env drain timeout = %v, want 17s", got)
	}

	t.Setenv(envShutdownDrainTimeout, "not-a-duration")
	if got := resolveShutdownDrainTimeout(cfg); got != defaultShutdownDrainTimeout {
		t.Fatalf("invalid env fallback = %v, want %v", got, defaultShutdownDrainTimeout)
	}

	t.Setenv(envShutdownDrainTimeout, "-5s")
	if got := resolveShutdownDrainTimeout(cfg); got != defaultShutdownDrainTimeout {
		t.Fatalf("non-positive env fallback = %v, want %v", got, defaultShutdownDrainTimeout)
	}

	// Never fall below the 4s log-flush bound even when shutdown_timeout or env is shorter.
	t.Setenv(envShutdownDrainTimeout, "200ms")
	if got := resolveShutdownDrainTimeout(cfg); got != minShutdownDrainTimeout {
		t.Fatalf("short env drain timeout = %v, want %v", got, minShutdownDrainTimeout)
	}

	t.Setenv(envShutdownDrainTimeout, "")
	shortCfg := config.DefaultConfig()
	shortCfg.Server.ShutdownTimeout = 300 * time.Millisecond
	if got := resolveShutdownDrainTimeout(shortCfg); got != minShutdownDrainTimeout {
		t.Fatalf("short shutdown_timeout floor = %v, want %v", got, minShutdownDrainTimeout)
	}

	midCfg := config.DefaultConfig()
	midCfg.Server.ShutdownTimeout = 10 * time.Second
	if got := resolveShutdownDrainTimeout(midCfg); got != 10*time.Second {
		t.Fatalf("mid shutdown_timeout = %v, want 10s", got)
	}
}

func TestExecuteGracefulShutdown_DrainsBufferedStateBeforeClosingRedis(t *testing.T) {
	// Capture structured shutdown log to verify counts are logged without secrets.
	var logBuf bytes.Buffer
	prevLogger := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logBuf, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prevLogger) })

	// 1. Real logging plugin + webhook flusher with buffered record.
	var deliveredCount atomic.Int64
	const secretToken = "whsec_super_secret_do_not_log"
	webhook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload struct {
			Records []json.RawMessage `json:"logs"`
		}
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		deliveredCount.Add(int64(len(payload.Records)))
		w.WriteHeader(http.StatusOK)
	}))
	defer webhook.Close()

	logPlugin := loggingplugin.New(config.RequestLoggingConfig{Enabled: true}, tenant.NewStore())
	flusher := loggingplugin.NewLogFlusher(webhook.URL, secretToken, time.Hour, 100)
	logPlugin.SetFlusher(flusher)
	flusherCtx, flusherCancel := context.WithCancel(context.Background())
	defer flusherCancel()
	go flusher.Run(flusherCtx)

	rc := models.AcquireRequestContext()
	rc.RequestID = "req-shutdown-drain"
	rc.Model = "gpt-4o"
	rc.Provider = "openai"
	logPlugin.ProcessResponse(context.Background(), rc)
	rc.Release()

	// 2. Real credits plugin with an unrecorded charge buffered in memory.
	ks := auth.NewKeyStore(config.AuthConfig{
		Enabled: true,
		Keys: []config.AuthKeyConfig{
			{Key: "sk-agentcc-managed-drain", Name: "managed-drain", KeyType: "managed", CreditBalance: 10.0},
		},
	})
	var managedKey *auth.APIKey
	for _, k := range ks.List() {
		if k.Name == "managed-drain" {
			managedKey = k
			break
		}
	}
	if managedKey == nil {
		t.Fatal("managed-drain key not found")
	}

	var mu sync.Mutex
	var order []string
	var redisClosed bool
	var creditsFlushedBalance int64 = 10_000_000

	credStore := &shutdownTestRedisCredit{
		available:  true,
		failWrites: true,
		balance:    creditsFlushedBalance,
		onWrite: func(amt int64) {
			mu.Lock()
			defer mu.Unlock()
			if redisClosed {
				t.Error("credits drain attempted write after Redis was closed")
			}
			order = append(order, "credits_drain")
			creditsFlushedBalance -= amt
		},
	}
	credPlugin := creditsplugin.New(true, ks)
	credPlugin.SetRedisCredit(credStore)

	// Charge while Redis refuses writes so it buffers in-memory.
	chargeRC := models.AcquireRequestContext()
	chargeRC.Metadata["key_type"] = "managed"
	chargeRC.Metadata["auth_key_id"] = managedKey.ID
	chargeRC.Metadata["cost"] = "0.25"
	credPlugin.ProcessResponse(context.Background(), chargeRC)
	chargeRC.Release()

	// Redis recovers before shutdown.
	credStore.failWrites = false

	// 3. Real MCP credits holder with a pending settlement queued in memory.
	memLedger := billing.NewMemoryLedger()
	if _, err := memLedger.Grant(context.Background(), "org-drain", billing.GrantPush{GrantedTotalMicros: 1_000_000, Version: 1}); err != nil {
		t.Fatalf("grant: %v", err)
	}
	if _, err := memLedger.Reserve(context.Background(), "org-drain", "hold-drain", 100_000, time.Minute, billing.ReserveNew); err != nil {
		t.Fatalf("reserve: %v", err)
	}
	mcpHolder := &mcpOrgCreditsHolder{
		ledger: creditsplugin.NewOrgLedger(memLedger),
	}
	mcpHolder.enqueuePending(pendingMCPSettlement{
		orgID:  "org-drain",
		holdID: "hold-drain",
		rec: billing.Settlement{
			RequestID:    "req-mcp-drain",
			OrgID:        "org-drain",
			BilledMicros: 40_000,
			HoldMicros:   100_000,
			Provider:     "mcp",
			TsMs:         time.Now().UnixMilli(),
		},
		firstSeenAt: time.Now().UTC(),
	})

	serverCtx, serverCancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer serverCancel()
	summary := executeGracefulShutdown(serverCtx, 5*time.Second, shutdownDrainTargets{
		stopServer: func(context.Context) error {
			mu.Lock()
			order = append(order, "stop_server")
			mu.Unlock()
			return nil
		},
		drainCredits: credPlugin.Drain,
		drainMCPCredits: func(ctx context.Context) (int, int) {
			mu.Lock()
			if redisClosed {
				t.Error("mcp credits drain ran after Redis was closed")
			}
			order = append(order, "mcp_drain")
			mu.Unlock()
			before := mcpHolder.PendingCount()
			remaining := mcpHolder.FlushPending(ctx)
			return before, remaining
		},
		closeLogging: func(ctx context.Context) {
			mu.Lock()
			if redisClosed {
				t.Error("logging drain ran after Redis was closed")
			}
			order = append(order, "logging_close")
			mu.Unlock()
			logPlugin.CloseContext(ctx)
		},
		droppedLogs: logPlugin.Dropped,
		closeAlerts: func(ctx context.Context) int {
			if _, ok := ctx.Deadline(); !ok {
				t.Error("the alerts being sent have no time limit")
			}
			mu.Lock()
			order = append(order, "alerts_close")
			mu.Unlock()
			return 3
		},
		closeAudit: func() {
			mu.Lock()
			order = append(order, "audit_close")
			mu.Unlock()
		},
		closeOTel: func() {
			mu.Lock()
			order = append(order, "otel_close")
			mu.Unlock()
		},
		closeRedis: func() {
			mu.Lock()
			redisClosed = true
			order = append(order, "redis_close")
			mu.Unlock()
		},
	})

	if summary.ServerErr != nil || summary.TimedOut {
		t.Fatalf("unexpected shutdown summary: %+v", summary)
	}
	if summary.Credits.UnrecordedFlushed != 1 || summary.Credits.UnrecordedRemaining != 0 {
		t.Fatalf("credits drain = %+v, want UnrecordedFlushed=1 Remaining=0", summary.Credits)
	}
	if summary.MCPPendingBefore != 1 || summary.MCPPendingRemaining != 0 {
		t.Fatalf("mcp drain = before:%d remaining:%d, want 1/0", summary.MCPPendingBefore, summary.MCPPendingRemaining)
	}
	if deliveredCount.Load() != 1 {
		t.Fatalf("delivered webhook logs = %d, want 1", deliveredCount.Load())
	}
	if summary.LogsDropped != 0 {
		t.Fatalf("LogsDropped = %d, want 0", summary.LogsDropped)
	}
	if summary.AlertsUnsent != 3 {
		t.Fatalf("AlertsUnsent = %d, want 3", summary.AlertsUnsent)
	}

	mu.Lock()
	gotOrder := append([]string(nil), order...)
	mu.Unlock()
	wantOrder := []string{"stop_server", "credits_drain", "mcp_drain", "logging_close", "audit_close", "otel_close", "alerts_close", "redis_close"}
	if strings.Join(gotOrder, ",") != strings.Join(wantOrder, ",") {
		t.Fatalf("shutdown order = %v, want %v", gotOrder, wantOrder)
	}

	logs := logBuf.String()
	if !strings.Contains(logs, "graceful shutdown drain complete") {
		t.Fatalf("missing summary log: %s", logs)
	}
	if strings.Contains(logs, secretToken) || strings.Contains(logs, "sk-agentcc-managed-drain") {
		t.Fatalf("shutdown summary leaked secret: %s", logs)
	}
}

func TestExecuteGracefulShutdown_BoundedTimeoutDoesNotHang(t *testing.T) {
	blockCh := make(chan struct{})
	defer close(blockCh)

	serverCtx := context.Background()
	var auditCalled, otelCalled, redisClosed atomic.Bool
	start := time.Now()
	summary := executeGracefulShutdown(serverCtx, 60*time.Millisecond, shutdownDrainTargets{
		stopServer: func(context.Context) error {
			return errors.New("server shutdown deadline exceeded")
		},
		closeAudit: func() {
			auditCalled.Store(true)
			<-blockCh
		},
		closeOTel: func() {
			otelCalled.Store(true)
			<-blockCh
		},
		closeRedis: func() {
			redisClosed.Store(true)
		},
	})
	elapsed := time.Since(start)

	if elapsed > 2*time.Second {
		t.Fatalf("shutdown hung for %v despite 60ms drain deadline", elapsed)
	}
	if summary.ServerErr == nil {
		t.Fatal("expected ServerErr to be preserved")
	}
	if !auditCalled.Load() || !otelCalled.Load() {
		t.Fatalf("expected both audit and OTel closers to be invoked boundedly; audit=%v otel=%v", auditCalled.Load(), otelCalled.Load())
	}
	if !summary.TimedOut || !summary.AuditTimedOut || !summary.OTelTimedOut {
		t.Fatalf("expected TimedOut=true, AuditTimedOut=true, OTelTimedOut=true, got %+v", summary)
	}
	if !redisClosed.Load() {
		t.Fatal("expected closeRedis to still execute even after drain timeout")
	}
}

func TestExecuteGracefulShutdown_StopServerOutlastsDrainStillFlushesAll(t *testing.T) {
	for _, tc := range []struct {
		name      string
		serverErr error
	}{
		{name: "server_shutdown_times_out", serverErr: context.DeadlineExceeded},
		{name: "server_shutdown_clean_but_slower_than_drain", serverErr: nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var deliveredCount atomic.Int64
			webhook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var payload struct {
					Records []json.RawMessage `json:"logs"`
				}
				if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
					w.WriteHeader(http.StatusBadRequest)
					return
				}
				deliveredCount.Add(int64(len(payload.Records)))
				w.WriteHeader(http.StatusOK)
			}))
			defer webhook.Close()

			logPlugin := loggingplugin.New(config.RequestLoggingConfig{Enabled: true}, tenant.NewStore())
			flusher := loggingplugin.NewLogFlusher(webhook.URL, "", time.Hour, 100)
			logPlugin.SetFlusher(flusher)
			flusherCtx, flusherCancel := context.WithCancel(context.Background())
			defer flusherCancel()
			go flusher.Run(flusherCtx)

			rc := models.AcquireRequestContext()
			rc.RequestID = "req-slow-stop-server"
			rc.Model = "gpt-4o"
			rc.Provider = "openai"
			logPlugin.ProcessResponse(context.Background(), rc)
			rc.Release()

			var mu sync.Mutex
			var order []string
			var creditsCtxOK, mcpCtxOK, logCtxOK, auditCalled, otelCalled, redisClosed atomic.Bool

			const drainTimeout = 100 * time.Millisecond
			summary := executeGracefulShutdown(context.Background(), drainTimeout, shutdownDrainTargets{
				stopServer: func(context.Context) error {
					// Outlast drainTimeout by >2x to prove drainCtx starts AFTER stopServer returns.
					time.Sleep(250 * time.Millisecond)
					mu.Lock()
					order = append(order, "stop_server")
					mu.Unlock()
					return tc.serverErr
				},
				drainCredits: func(ctx context.Context) creditsplugin.DrainSummary {
					if ctx.Err() == nil {
						creditsCtxOK.Store(true)
					}
					mu.Lock()
					order = append(order, "credits_drain")
					mu.Unlock()
					return creditsplugin.DrainSummary{KeysAttempted: 1, UnrecordedFlushed: 1}
				},
				drainMCPCredits: func(ctx context.Context) (int, int) {
					if ctx.Err() == nil {
						mcpCtxOK.Store(true)
					}
					mu.Lock()
					order = append(order, "mcp_drain")
					mu.Unlock()
					return 1, 0
				},
				closeLogging: func(ctx context.Context) {
					if ctx.Err() == nil {
						logCtxOK.Store(true)
					}
					mu.Lock()
					order = append(order, "logging_close")
					mu.Unlock()
					logPlugin.CloseContext(ctx)
				},
				droppedLogs: logPlugin.Dropped,
				closeAudit: func() {
					auditCalled.Store(true)
					mu.Lock()
					order = append(order, "audit_close")
					mu.Unlock()
				},
				closeOTel: func() {
					otelCalled.Store(true)
					mu.Lock()
					order = append(order, "otel_close")
					mu.Unlock()
				},
				closeRedis: func() {
					redisClosed.Store(true)
					mu.Lock()
					order = append(order, "redis_close")
					mu.Unlock()
				},
			})

			if !errors.Is(summary.ServerErr, tc.serverErr) {
				t.Fatalf("ServerErr = %v, want %v", summary.ServerErr, tc.serverErr)
			}
			if summary.TimedOut {
				t.Fatalf("unexpected TimedOut=true: %+v", summary)
			}
			if !creditsCtxOK.Load() || summary.Credits.UnrecordedFlushed != 1 {
				t.Fatalf("credits drain did not get live post-shutdown context: ok=%v summary=%+v", creditsCtxOK.Load(), summary.Credits)
			}
			if !mcpCtxOK.Load() || summary.MCPPendingBefore != 1 || summary.MCPPendingRemaining != 0 {
				t.Fatalf("mcp drain did not get live post-shutdown context: ok=%v before=%d rem=%d", mcpCtxOK.Load(), summary.MCPPendingBefore, summary.MCPPendingRemaining)
			}
			if !logCtxOK.Load() || deliveredCount.Load() != 1 {
				t.Fatalf("logging flush failed after slow stopServer: ctxOK=%v delivered=%d", logCtxOK.Load(), deliveredCount.Load())
			}
			if !auditCalled.Load() || !otelCalled.Load() || !redisClosed.Load() {
				t.Fatalf("closers skipped: audit=%v otel=%v redis=%v", auditCalled.Load(), otelCalled.Load(), redisClosed.Load())
			}
			mu.Lock()
			gotOrder := append([]string(nil), order...)
			mu.Unlock()
			wantOrder := []string{"stop_server", "credits_drain", "mcp_drain", "logging_close", "audit_close", "otel_close", "redis_close"}
			if strings.Join(gotOrder, ",") != strings.Join(wantOrder, ",") {
				t.Fatalf("order = %v, want %v", gotOrder, wantOrder)
			}
		})
	}
}

func TestExecuteGracefulShutdown_ExpiredDrainStillRunsLoggingAuditAndOTelBounded(t *testing.T) {
	var logCalled, auditCalled, otelCalled, redisClosed atomic.Bool
	var logCtxErr, auditDone, otelDone atomic.Bool

	summary := executeGracefulShutdown(context.Background(), 50*time.Millisecond, shutdownDrainTargets{
		drainCredits: func(ctx context.Context) creditsplugin.DrainSummary {
			// Exhaust the shared drainCtx completely before logging/audit/OTel run.
			<-ctx.Done()
			return creditsplugin.DrainSummary{TimedOut: true}
		},
		closeLogging: func(ctx context.Context) {
			logCalled.Store(true)
			logCtxErr.Store(ctx.Err() != nil)
		},
		closeAudit: func() {
			auditCalled.Store(true)
			auditDone.Store(true)
		},
		closeOTel: func() {
			otelCalled.Store(true)
			otelDone.Store(true)
		},
		closeRedis: func() {
			redisClosed.Store(true)
		},
	})

	if !summary.TimedOut {
		t.Fatalf("expected TimedOut=true when drainCredits exhausted drainCtx, got %+v", summary)
	}
	if !logCalled.Load() || logCtxErr.Load() {
		t.Fatalf("expected closeLogging to receive a fresh bounded context; called=%v ctxErr=%v", logCalled.Load(), logCtxErr.Load())
	}
	if !auditCalled.Load() || !auditDone.Load() || summary.AuditTimedOut {
		t.Fatalf("expected closeAudit to run and complete boundedly; called=%v timedOut=%v", auditCalled.Load(), summary.AuditTimedOut)
	}
	if !otelCalled.Load() || !otelDone.Load() || summary.OTelTimedOut {
		t.Fatalf("expected closeOTel to run and complete boundedly; called=%v timedOut=%v", otelCalled.Load(), summary.OTelTimedOut)
	}
	if !redisClosed.Load() {
		t.Fatal("expected closeRedis to run")
	}
}

type shutdownTestRedisCredit struct {
	available  bool
	failWrites bool
	balance    int64
	onWrite    func(amount int64)
}

func (s *shutdownTestRedisCredit) Available() bool { return s.available }
func (s *shutdownTestRedisCredit) GetBalance(string) (int64, bool) {
	return s.balance, s.available
}
func (s *shutdownTestRedisCredit) DeductMicros(_ string, amt int64) (int64, bool) {
	if s.failWrites {
		return -1, false
	}
	s.balance -= amt
	if s.onWrite != nil {
		s.onWrite(amt)
	}
	return s.balance, true
}
func (s *shutdownTestRedisCredit) ForceDeductMicros(id string, amt int64) (int64, bool) {
	return s.DeductMicros(id, amt)
}
