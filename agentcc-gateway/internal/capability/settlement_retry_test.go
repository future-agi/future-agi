package capability

import (
	"context"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/billing"
)

type flakyCapabilityLedger struct {
	*billing.MemoryLedger
	mu          sync.Mutex
	failCount   int
	commitFirst bool
	settleCalls int
}

func (f *flakyCapabilityLedger) Settle(ctx context.Context, orgID, holdID string, rec billing.Settlement) (billing.SettleResult, error) {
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

func TestCapability_SpendSurvivesTwoFailedSettleCallsAndReplays(t *testing.T) {
	t.Parallel()

	spoolDir := t.TempDir()
	spool, err := billing.NewFileSettlementSpool(spoolDir)
	if err != nil {
		t.Fatalf("NewFileSettlementSpool: %v", err)
	}

	mem := billing.NewMemoryLedger()
	flaky := &flakyCapabilityLedger{MemoryLedger: mem, failCount: 2}
	tc := newTestCore(t, coreSetup{
		capability: "echo",
		cards:      []*Card{card("echo", "echo-a", 0.01)},
		managed:    []string{"echo-a"},
		ledger:     flaky,
		markupBps:  500,
	})
	tc.Core.pendingSettlements.SetStore(spool)
	grant(t, flaky, testOrg, 100_000)

	_, res, err := tc.call(t, "req-cap-survive", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true)})
	if err != nil {
		t.Fatalf("call failed: %v", err)
	}
	const wantMicros = 10_500 // $0.01 + 5% markup
	if got := res.Attempts[0].BilledCostMicros; got != wantMicros {
		t.Fatalf("billed %d micros, want %d", got, wantMicros)
	}

	// Both immediate Settle calls failed: hold stays reserved and spend is durably queued.
	if out := outbox(t, mem, testOrg); len(out) != 0 {
		t.Fatalf("outbox immediately after 2 failed settles = %v, want empty", out)
	}
	if acct := account(t, mem, testOrg); acct.SpentMicros != 0 || acct.HeldMicros != wantMicros {
		t.Fatalf("account after 2 failed settles = %+v, want SpentMicros=0 HeldMicros=%d", acct, wantMicros)
	}
	if got := tc.PendingSettlementCount(); got != 1 {
		t.Fatalf("PendingSettlementCount() = %d, want 1", got)
	}

	spooled, err := spool.LoadAll(context.Background())
	if err != nil {
		t.Fatalf("spool.LoadAll: %v", err)
	}
	if len(spooled) != 1 {
		t.Fatalf("spooled entries = %d, want 1", len(spooled))
	}

	// Once ledger recovers, DrainSettlements replays the spend and clears the spool.
	before, remaining := tc.DrainSettlements(context.Background())
	if before != 1 || remaining != 0 {
		t.Fatalf("DrainSettlements() = (%d, %d), want (1, 0)", before, remaining)
	}
	if acct := account(t, mem, testOrg); acct.SpentMicros != wantMicros || acct.HeldMicros != 0 {
		t.Fatalf("account after replay = %+v, want SpentMicros=%d HeldMicros=0", acct, wantMicros)
	}
	out := outbox(t, mem, testOrg)
	if len(out) != 1 || out[0]["kind"] != "spend" || out[0]["request_id"] != "req-cap-survive.1" || out[0]["billed_micros"] != "10500" {
		t.Fatalf("outbox after replay = %v, want single 10500-micro spend for req-cap-survive.1", out)
	}
}

func TestCapability_SpendSurvivesRestartViaSpool(t *testing.T) {
	t.Parallel()

	spoolDir := t.TempDir()
	spool1, err := billing.NewFileSettlementSpool(spoolDir)
	if err != nil {
		t.Fatalf("NewFileSettlementSpool: %v", err)
	}

	mem := billing.NewMemoryLedger()
	flaky := &flakyCapabilityLedger{MemoryLedger: mem, failCount: 10}
	tc := newTestCore(t, coreSetup{
		capability: "echo",
		cards:      []*Card{card("echo", "echo-a", 0.01)},
		managed:    []string{"echo-a"},
		ledger:     flaky,
		markupBps:  500,
	})
	tc.Core.pendingSettlements.SetStore(spool1)
	grant(t, flaky, testOrg, 100_000)

	if _, _, err := tc.call(t, "req-cap-restart", "echo", Request{Org: orgConfig("echo", []string{"echo-a"}, true)}); err != nil {
		t.Fatalf("call failed: %v", err)
	}
	if got := tc.PendingSettlementCount(); got != 1 {
		t.Fatalf("PendingSettlementCount() = %d, want 1", got)
	}

	// Simulate gateway restart with a new Core backed by the same spool dir and recovered ledger.
	spool2, err := billing.NewFileSettlementSpool(spoolDir)
	if err != nil {
		t.Fatalf("NewFileSettlementSpool(restart): %v", err)
	}
	restarted := NewCore(Options{
		Ledger:          mem,
		SettlementStore: spool2,
	})
	ctx, cancel := context.WithCancel(context.Background())
	restarted.StartSettlementReplay(ctx)
	restarted.StopSettlementReplay()
	cancel()

	if rem := restarted.ReplayPendingSettlements(context.Background()); rem != 0 {
		t.Fatalf("ReplayPendingSettlements() remaining = %d, want 0", rem)
	}
	if acct := account(t, mem, testOrg); acct.SpentMicros != 10_500 || acct.HeldMicros != 0 {
		t.Fatalf("account after restart replay = %+v, want SpentMicros=10500 HeldMicros=0", acct)
	}
	out := outbox(t, mem, testOrg)
	if len(out) != 1 || out[0]["request_id"] != "req-cap-restart.1" || out[0]["billed_micros"] != "10500" {
		t.Fatalf("outbox after restart replay = %v, want single 10500-micro spend for req-cap-restart.1", out)
	}
}
