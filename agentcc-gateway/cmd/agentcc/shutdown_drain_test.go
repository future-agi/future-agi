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
	drainCtx, drainCancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer drainCancel()

	summary := executeGracefulShutdown(serverCtx, drainCtx, shutdownDrainTargets{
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

	mu.Lock()
	gotOrder := append([]string(nil), order...)
	mu.Unlock()
	wantOrder := []string{"stop_server", "credits_drain", "mcp_drain", "logging_close", "audit_close", "otel_close", "redis_close"}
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
	drainCtx, cancel := context.WithTimeout(context.Background(), 60*time.Millisecond)
	defer cancel()

	var redisClosed atomic.Bool
	start := time.Now()
	summary := executeGracefulShutdown(serverCtx, drainCtx, shutdownDrainTargets{
		stopServer: func(context.Context) error {
			return errors.New("server shutdown deadline exceeded")
		},
		closeAudit: func() {
			<-blockCh
		},
		closeOTel: func() {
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
	if !summary.TimedOut || !summary.AuditTimedOut {
		t.Fatalf("expected TimedOut=true and AuditTimedOut=true, got %+v", summary)
	}
	if !redisClosed.Load() {
		t.Fatal("expected closeRedis to still execute even after drain timeout")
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
