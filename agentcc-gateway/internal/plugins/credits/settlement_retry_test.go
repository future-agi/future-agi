package credits

import (
	"context"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/billing"
)

type flakyOrgSettleLedger struct {
	*billing.MemoryLedger
	mu          sync.Mutex
	failCount   int
	commitFirst bool
	settleCalls int
}

func (f *flakyOrgSettleLedger) Settle(ctx context.Context, orgID, holdID string, rec billing.Settlement) (billing.SettleResult, error) {
	f.mu.Lock()
	f.settleCalls++
	n := f.settleCalls
	fail := n <= f.failCount
	commitFirst := f.commitFirst
	f.mu.Unlock()

	if fail {
		if commitFirst && n == 1 {
			_, _ = f.MemoryLedger.Settle(ctx, orgID, holdID, rec)
		}
		return billing.SettleResult{}, billing.ErrUnavailable
	}
	return f.MemoryLedger.Settle(ctx, orgID, holdID, rec)
}

func TestManagedCredits_SpendSurvivesTwoFailedSettleCallsAndReplays(t *testing.T) {
	t.Parallel()

	spoolDir := t.TempDir()
	spool, err := billing.NewFileSettlementSpool(spoolDir)
	if err != nil {
		t.Fatalf("NewFileSettlementSpool: %v", err)
	}

	g := newManagedGateway(t, 1_000_000)
	flaky := &flakyOrgSettleLedger{MemoryLedger: g.mem, failCount: 2}
	g.plugin.SetSettlementStore(spool)
	g.plugin.SetOrgLedger(NewOrgLedger(flaky), true)

	rc := managedRequest("req-survive-1", 100)
	g.plugin.ProcessRequest(context.Background(), rc)
	rc.Billing.BilledMicros = 1_500
	g.plugin.ProcessResponse(context.Background(), rc)
	rc.Release() // finalizer must not void after failed settle

	// Both immediate tries failed: hold was not voided and spend is durably queued.
	if out := g.mem.Outbox(testOrg); len(out) != 0 {
		t.Fatalf("outbox immediately after 2 failed settles = %v, want empty", out)
	}
	if a := g.account(t); a.HeldMicros != 3_541 || a.SpentMicros != 0 {
		t.Fatalf("account after 2 failed settles = %+v, want HeldMicros=3541 SpentMicros=0", a)
	}
	if got := g.plugin.PendingSettlementCount(); got != 1 {
		t.Fatalf("PendingSettlementCount() = %d, want 1", got)
	}

	// Verify durable spool wrote the record to disk.
	spooled, err := spool.LoadAll(context.Background())
	if err != nil {
		t.Fatalf("spool.LoadAll: %v", err)
	}
	if len(spooled) != 1 {
		t.Fatalf("spooled entries = %d, want 1", len(spooled))
	}

	// Drain replays the queued settlement once the ledger recovers.
	summary := g.plugin.Drain(context.Background())
	if summary.OrgSettlementsFlushed != 1 || summary.OrgSettlementsRemaining != 0 {
		t.Fatalf("Drain() = %+v, want OrgSettlementsFlushed=1 OrgSettlementsRemaining=0", summary)
	}
	if got := g.plugin.PendingSettlementCount(); got != 0 {
		t.Fatalf("PendingSettlementCount() after Drain = %d, want 0", got)
	}
	if a := g.account(t); a.SpentMicros != 1_500 || a.HeldMicros != 0 {
		t.Fatalf("account after replay = %+v, want SpentMicros=1500 HeldMicros=0", a)
	}
	out := g.mem.Outbox(testOrg)
	if len(out) != 1 || out[0]["kind"] != "spend" || out[0]["request_id"] != "req-survive-1" || out[0]["billed_micros"] != "1500" {
		t.Fatalf("outbox after replay = %v, want single 1500-micro spend for req-survive-1", out)
	}
}

func TestManagedCredits_SpendSurvivesRestartViaSpool(t *testing.T) {
	t.Parallel()

	spoolDir := t.TempDir()
	spool1, err := billing.NewFileSettlementSpool(spoolDir)
	if err != nil {
		t.Fatalf("NewFileSettlementSpool: %v", err)
	}

	g := newManagedGateway(t, 1_000_000)
	flaky := &flakyOrgSettleLedger{MemoryLedger: g.mem, failCount: 10}
	g.plugin.SetSettlementStore(spool1)
	g.plugin.SetOrgLedger(NewOrgLedger(flaky), true)

	rc := managedRequest("req-restart-1", 100)
	g.plugin.ProcessRequest(context.Background(), rc)
	rc.Billing.BilledMicros = 2_250
	g.plugin.ProcessResponse(context.Background(), rc)
	rc.Release()

	if got := g.plugin.PendingSettlementCount(); got != 1 {
		t.Fatalf("PendingSettlementCount() = %d, want 1", got)
	}

	// Simulate gateway restart: new Plugin reading the same spool directory with
	// a recovered ledger pointing at the same underlying MemoryLedger.
	spool2, err := billing.NewFileSettlementSpool(spoolDir)
	if err != nil {
		t.Fatalf("NewFileSettlementSpool(restart): %v", err)
	}
	restarted := New(true, nil)
	restarted.SetSettlementStore(spool2)
	restarted.SetOrgLedger(NewOrgLedger(g.mem), true)
	ctx, cancel := context.WithCancel(context.Background())
	restarted.StartSettlementReplay(ctx)
	restarted.StopSettlementReplay()
	cancel()

	if rem := restarted.ReplayPendingSettlements(context.Background()); rem != 0 {
		t.Fatalf("ReplayPendingSettlements() remaining = %d, want 0", rem)
	}
	if a := g.account(t); a.SpentMicros != 2_250 || a.HeldMicros != 0 {
		t.Fatalf("account after restart replay = %+v, want SpentMicros=2250 HeldMicros=0", a)
	}
	out := g.mem.Outbox(testOrg)
	if len(out) != 1 || out[0]["request_id"] != "req-restart-1" || out[0]["billed_micros"] != "2250" {
		t.Fatalf("outbox after restart replay = %v, want single 2250-micro spend for req-restart-1", out)
	}
}

func TestManagedCredits_AmbiguousSettleReplayNeverDoubleCounts(t *testing.T) {
	t.Parallel()

	g := newManagedGateway(t, 1_000_000)
	flaky := &flakyOrgSettleLedger{MemoryLedger: g.mem, failCount: 2, commitFirst: true}
	g.plugin.SetOrgLedger(NewOrgLedger(flaky), true)

	rc := managedRequest("req-ambig-1", 100)
	g.plugin.ProcessRequest(context.Background(), rc)
	rc.Billing.BilledMicros = 1_500
	g.plugin.ProcessResponse(context.Background(), rc)
	rc.Release()

	if got := g.plugin.PendingSettlementCount(); got != 1 {
		t.Fatalf("PendingSettlementCount() = %d, want 1", got)
	}
	if rem := g.plugin.ReplayPendingSettlements(context.Background()); rem != 0 {
		t.Fatalf("ReplayPendingSettlements() remaining = %d, want 0", rem)
	}
	if a := g.account(t); a.SpentMicros != 1_500 || a.HeldMicros != 0 {
		t.Fatalf("account after idempotent replay = %+v, want SpentMicros=1500 HeldMicros=0", a)
	}
	if out := g.mem.Outbox(testOrg); len(out) != 1 {
		t.Fatalf("outbox len = %d, want 1 (no double-count)", len(out))
	}
}
