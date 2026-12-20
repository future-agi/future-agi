package billing

import (
	"context"
	"fmt"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// TestMemoryLedger_ParallelBurstAtomicCapAndNoDoubleCharge stresses atomic
// reserve/settle/refund under a 64-goroutine burst against a strict hard cap
// (0 overdraft) and proves:
//   - exact admission count (no race, no negative balance),
//   - unused reserved funds are refunded on partial settle,
//   - cancelled/failed streams (Void) charge 0 and release 100% of their hold,
//   - duplicate Settle/Void calls on the same holdID are idempotent (0 double-charge).
func TestMemoryLedger_ParallelBurstAtomicCapAndNoDoubleCharge(t *testing.T) {
	ctx := context.Background()
	ledger := NewMemoryLedger()
	ledger.SetMaxOverdraftMicros(0)

	const (
		org            = "org-burst"
		grantMicros    = int64(1_000_000) // $1.00 hard cap
		holdMicros     = int64(50_000)    // $0.05 per request -> max 20 concurrent holds
		burstGoroutine = 64
	)
	if _, err := ledger.Grant(ctx, org, GrantPush{
		GrantedTotalMicros: grantMicros,
		Version:            1,
	}); err != nil {
		t.Fatalf("Grant: %v", err)
	}

	var admitted atomic.Int32
	var refused atomic.Int32
	var admittedIDs sync.Map

	var wg sync.WaitGroup
	for i := 0; i < burstGoroutine; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			holdID := fmt.Sprintf("req-%03d", idx)
			res, err := ledger.Reserve(ctx, org, holdID, holdMicros, time.Minute, ReserveNew)
			if err != nil {
				t.Errorf("Reserve %s error: %v", holdID, err)
				return
			}
			if res.Status == ReserveOK {
				admitted.Add(1)
				admittedIDs.Store(holdID, idx)
			} else {
				refused.Add(1)
			}
		}(i)
	}
	wg.Wait()

	if got := admitted.Load(); got != 20 {
		t.Fatalf("admitted = %d, want exactly 20 (refused=%d)", got, refused.Load())
	}
	if got := refused.Load(); got != burstGoroutine-20 {
		t.Fatalf("refused = %d, want %d", got, burstGoroutine-20)
	}

	acct, err := ledger.Account(ctx, org)
	if err != nil {
		t.Fatalf("Account: %v", err)
	}
	if acct.HeldMicros != grantMicros || acct.AvailableMicros() != 0 {
		t.Fatalf("post-burst account = %+v, want HeldMicros=%d AvailableMicros=0", acct, grantMicros)
	}

	// Concurrently settle half at $0.02 (refunding $0.03 each) and void half
	// (simulating cancelled/failed streams), calling Settle/Void TWICE per
	// holdID to prove zero double-charge.
	var expectedSpend atomic.Int64
	admittedIDs.Range(func(k, v any) bool {
		holdID := k.(string)
		idx := v.(int)
		wg.Add(1)
		go func() {
			defer wg.Done()
			if idx%2 == 0 {
				actual := int64(20_000)
				expectedSpend.Add(actual)
				rec := Settlement{RequestID: holdID, OrgID: org, BilledMicros: actual}
				r1, err := ledger.Settle(ctx, org, holdID, rec)
				if err != nil || !r1.Applied {
					t.Errorf("first Settle %s = (%+v, %v), want Applied=true", holdID, r1, err)
				}
				// Replay Settle: must be idempotent no-op (zero double-charge).
				r2, err := ledger.Settle(ctx, org, holdID, rec)
				if err != nil || r2.Applied {
					t.Errorf("duplicate Settle %s = (%+v, %v), want Applied=false", holdID, r2, err)
				}
			} else {
				rec := Settlement{RequestID: holdID, OrgID: org}
				r1, err := ledger.Void(ctx, org, holdID, rec)
				if err != nil || !r1.Applied {
					t.Errorf("first Void %s = (%+v, %v), want Applied=true", holdID, r1, err)
				}
				// Late Settle after Void: must NOT double-charge.
				r2, err := ledger.Settle(ctx, org, holdID, Settlement{RequestID: holdID, OrgID: org, BilledMicros: holdMicros})
				if err != nil || r2.Applied {
					t.Errorf("Settle after Void %s = (%+v, %v), want Applied=false", holdID, r2, err)
				}
			}
		}()
		return true
	})
	wg.Wait()

	acct, err = ledger.Account(ctx, org)
	if err != nil {
		t.Fatalf("Account after settlement: %v", err)
	}
	if acct.HeldMicros != 0 {
		t.Fatalf("HeldMicros after settle/void = %d, want 0 (leaked hold)", acct.HeldMicros)
	}
	if acct.SpentMicros != expectedSpend.Load() {
		t.Fatalf("SpentMicros = %d, want %d", acct.SpentMicros, expectedSpend.Load())
	}
	if acct.AvailableMicros() != grantMicros-expectedSpend.Load() || acct.AvailableMicros() < 0 {
		t.Fatalf("AvailableMicros = %d, want %d (never negative)", acct.AvailableMicros(), grantMicros-expectedSpend.Load())
	}
}
