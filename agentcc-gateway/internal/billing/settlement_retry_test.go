package billing

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

type stubSettlementReplayer struct {
	mu          sync.Mutex
	mem         *MemoryLedger
	failCount   int
	commitFirst bool
	calls       int
}

func (s *stubSettlementReplayer) Settle(ctx context.Context, orgID, holdID string, rec Settlement) (SettleResult, error) {
	s.mu.Lock()
	s.calls++
	n := s.calls
	fail := n <= s.failCount
	commitFirst := s.commitFirst
	s.mu.Unlock()

	if fail {
		if commitFirst && n == 1 {
			_, _ = s.mem.Settle(ctx, orgID, holdID, rec)
		}
		return SettleResult{}, ErrUnavailable
	}
	return s.mem.Settle(ctx, orgID, holdID, rec)
}

func TestSettlementRetryQueue_SurvivesRestartViaFileSpool(t *testing.T) {
	t.Parallel()

	spoolDir := t.TempDir()
	spool1, err := NewFileSettlementSpool(spoolDir)
	if err != nil {
		t.Fatalf("NewFileSettlementSpool: %v", err)
	}

	mem := NewMemoryLedger()
	if _, err := mem.Grant(context.Background(), "org-1", GrantPush{GrantedTotalMicros: 100_000, Version: 1}); err != nil {
		t.Fatal(err)
	}
	if _, err := mem.Reserve(context.Background(), "org-1", "req-restart-1", 10_000, time.Minute, ReserveNew); err != nil {
		t.Fatal(err)
	}

	replayer := &stubSettlementReplayer{mem: mem, failCount: 100}
	q1 := NewSettlementRetryQueue(replayer, SettlementRetryOptions{
		Component: "managed_credits",
		Store:     spool1,
	})
	rec := Settlement{RequestID: "req-restart-1", OrgID: "org-1", BilledMicros: 4_200, HoldMicros: 10_000}
	q1.Enqueue("org-1", "req-restart-1", rec, ErrUnavailable)

	if got := q1.PendingCount(); got != 1 {
		t.Fatalf("q1.PendingCount() = %d, want 1", got)
	}
	// Simulate process restart with a fresh spool reader and recovered ledger.
	spool2, err := NewFileSettlementSpool(spoolDir)
	if err != nil {
		t.Fatalf("NewFileSettlementSpool(restart): %v", err)
	}
	recovered := &stubSettlementReplayer{mem: mem, failCount: 0}
	q2 := NewSettlementRetryQueue(recovered, SettlementRetryOptions{
		Component: "managed_credits",
		Store:     spool2,
	})
	if err := q2.Load(context.Background()); err != nil {
		t.Fatalf("q2.Load: %v", err)
	}
	if got := q2.PendingCount(); got != 1 {
		t.Fatalf("q2.PendingCount() after Load = %d, want 1", got)
	}
	if rem := q2.Flush(context.Background()); rem != 0 {
		t.Fatalf("q2.Flush() remaining = %d, want 0", rem)
	}

	acct, err := mem.Account(context.Background(), "org-1")
	if err != nil {
		t.Fatal(err)
	}
	if acct.SpentMicros != 4_200 || acct.HeldMicros != 0 {
		t.Fatalf("account = %+v, want SpentMicros=4200 HeldMicros=0", acct)
	}
	if out := mem.Outbox("org-1"); len(out) != 1 || out[0]["billed_micros"] != "4200" {
		t.Fatalf("outbox = %v, want single 4200 spend record", out)
	}
	entries, err := spool2.LoadAll(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 0 {
		t.Fatalf("spool entries after replay = %d, want 0", len(entries))
	}
}

func TestSettlementRetryQueue_AmbiguousReplyNeverDoubleCounts(t *testing.T) {
	t.Parallel()

	mem := NewMemoryLedger()
	if _, err := mem.Grant(context.Background(), "org-1", GrantPush{GrantedTotalMicros: 100_000, Version: 1}); err != nil {
		t.Fatal(err)
	}
	if _, err := mem.Reserve(context.Background(), "org-1", "req-ambig-1", 10_000, time.Minute, ReserveNew); err != nil {
		t.Fatal(err)
	}

	replayer := &stubSettlementReplayer{mem: mem, failCount: 1, commitFirst: true}
	q := NewSettlementRetryQueue(replayer, SettlementRetryOptions{Component: "managed_credits"})
	rec := Settlement{RequestID: "req-ambig-1", OrgID: "org-1", BilledMicros: 3_500, HoldMicros: 10_000}

	// Simulate an initial Settle that wrote to the ledger before failing to ack.
	if _, err := replayer.Settle(context.Background(), "org-1", "req-ambig-1", rec); err == nil {
		t.Fatal("expected initial ambiguous Settle error")
	}
	q.Enqueue("org-1", "req-ambig-1", rec, ErrUnavailable)

	if rem := q.Flush(context.Background()); rem != 0 {
		t.Fatalf("Flush() remaining = %d, want 0", rem)
	}
	acct, err := mem.Account(context.Background(), "org-1")
	if err != nil {
		t.Fatal(err)
	}
	if acct.SpentMicros != 3_500 || acct.HeldMicros != 0 {
		t.Fatalf("account = %+v, want SpentMicros=3500 HeldMicros=0 (no double-count)", acct)
	}
	if out := mem.Outbox("org-1"); len(out) != 1 {
		t.Fatalf("outbox len = %d, want 1", len(out))
	}
}

func TestSettlementRetryQueue_BackgroundLoopReplaysAfterOutage(t *testing.T) {
	t.Parallel()

	mem := NewMemoryLedger()
	if _, err := mem.Grant(context.Background(), "org-1", GrantPush{GrantedTotalMicros: 100_000, Version: 1}); err != nil {
		t.Fatal(err)
	}
	if _, err := mem.Reserve(context.Background(), "org-1", "req-bg-1", 10_000, time.Minute, ReserveNew); err != nil {
		t.Fatal(err)
	}

	replayer := &stubSettlementReplayer{mem: mem, failCount: 2}
	q := NewSettlementRetryQueue(replayer, SettlementRetryOptions{
		Component:    "capability",
		TickInterval: 5 * time.Millisecond,
		BackoffBase:  5 * time.Millisecond,
		BackoffMax:   20 * time.Millisecond,
	})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	q.Start(ctx)
	defer q.Stop()

	q.Enqueue("org-1", "req-bg-1", Settlement{RequestID: "req-bg-1", OrgID: "org-1", BilledMicros: 2_750, HoldMicros: 10_000}, ErrUnavailable)

	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if q.PendingCount() == 0 {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if got := q.PendingCount(); got != 0 {
		t.Fatalf("PendingCount() = %d, want 0 after background recovery", got)
	}
	acct, err := mem.Account(context.Background(), "org-1")
	if err != nil {
		t.Fatal(err)
	}
	if acct.SpentMicros != 2_750 || acct.HeldMicros != 0 {
		t.Fatalf("account = %+v, want SpentMicros=2750 HeldMicros=0", acct)
	}
}

func TestSettlementRetryQueue_ExpiresPastMaxAgeOrMaxAttempts(t *testing.T) {
	t.Parallel()

	spool, err := NewFileSettlementSpool(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	now := time.Date(2026, 12, 22, 12, 0, 0, 0, time.UTC)
	mem := NewMemoryLedger()
	replayer := &stubSettlementReplayer{mem: mem, failCount: 100}
	q := NewSettlementRetryQueue(replayer, SettlementRetryOptions{
		Component:   "managed_credits",
		Store:       spool,
		MaxAttempts: 2,
		MaxAge:      30 * 24 * time.Hour, // must be clamped below SettledMarkerTTL
		Now:         func() time.Time { return now },
	})
	if q.maxAge >= SettledMarkerTTL {
		t.Fatalf("maxAge = %v, must stay strictly below SettledMarkerTTL (%v)", q.maxAge, SettledMarkerTTL)
	}

	q.Enqueue("org-1", "req-max-attempts", Settlement{RequestID: "req-max-attempts", OrgID: "org-1", BilledMicros: 100}, ErrUnavailable)
	if rem := q.Flush(context.Background()); rem != 1 {
		t.Fatalf("after 1st failed replay remaining = %d, want 1", rem)
	}
	if rem := q.Flush(context.Background()); rem != 0 {
		t.Fatalf("after 2nd failed replay (max attempts) remaining = %d, want 0", rem)
	}

	q.Enqueue("org-1", "req-max-age", Settlement{RequestID: "req-max-age", OrgID: "org-1", BilledMicros: 100}, ErrUnavailable)
	now = now.Add(SettledMarkerTTL)
	if rem := q.Flush(context.Background()); rem != 0 {
		t.Fatalf("after max age expiry remaining = %d, want 0", rem)
	}
	entries, err := spool.LoadAll(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 0 {
		t.Fatalf("spool entries after expiry = %d, want 0", len(entries))
	}
}

func TestNewFileSettlementSpool_ValidatesAndProbesDirectory(t *testing.T) {
	t.Parallel()

	if _, err := NewFileSettlementSpool("   "); err == nil {
		t.Fatal("expected error for blank spool dir")
	}

	blocker := filepath.Join(t.TempDir(), "not-a-dir")
	if err := os.WriteFile(blocker, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := NewFileSettlementSpool(filepath.Join(blocker, "managed_credits")); err == nil {
		t.Fatal("expected error when parent path is a regular file")
	}

	writable := filepath.Join(t.TempDir(), "nested", "managed_credits")
	spool, err := NewFileSettlementSpool(writable)
	if err != nil {
		t.Fatalf("NewFileSettlementSpool(writable): %v", err)
	}
	if got := spool.Dir(); got != writable {
		t.Fatalf("spool.Dir() = %q, want %q", got, writable)
	}
	entries, err := os.ReadDir(writable)
	if err != nil {
		t.Fatalf("ReadDir: %v", err)
	}
	if len(entries) != 0 {
		t.Fatalf("expected probe cleanup to leave empty dir, found %d entries", len(entries))
	}
	var nilSpool *FileSettlementSpool
	if got := nilSpool.Dir(); got != "" {
		t.Fatalf("nil FileSettlementSpool.Dir() = %q, want empty", got)
	}

	if os.Geteuid() != 0 {
		roDir := filepath.Join(t.TempDir(), "readonly")
		if err := os.MkdirAll(roDir, 0o500); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = os.Chmod(roDir, 0o700) })
		_, err := NewFileSettlementSpool(roDir)
		if err == nil {
			t.Fatal("expected error for read-only existing spool dir")
		}
		if !strings.Contains(err.Error(), "not writable") {
			t.Fatalf("expected write-probe error, got: %v", err)
		}
	}
}
