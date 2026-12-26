package billing

import (
	"context"
	"testing"
	"time"
)

func TestMemoryLedger_ReleaseAddFreesSkippedFallbackHoldForNextFallback(t *testing.T) {
	ctx := context.Background()
	l := NewMemoryLedger()
	const (
		org            = "org-fallback-release"
		holdID         = "req-fallback-release"
		balanceMicros  = 151_000 // $0.151
		primaryMicros  = 43_000  // $0.043
		fb1Micros      = 108_000 // $0.108
		fb2Micros      = 600     // $0.0006
		settledMicros  = 600
	)
	if _, err := l.Grant(ctx, org, GrantPush{GrantedMicros: balanceMicros, Version: 1}); err != nil {
		t.Fatalf("Grant: %v", err)
	}

	// Primary holds $0.043, then Fallback 1 adds $0.108 (total held = $0.151).
	res, err := l.Reserve(ctx, org, holdID, primaryMicros, time.Minute, ReserveNew)
	if err != nil || res.Status != ReserveOK {
		t.Fatalf("primary Reserve: status=%v err=%v", res.Status, err)
	}
	res, err = l.Reserve(ctx, org, holdID, fb1Micros, time.Minute, ReserveAdd)
	if err != nil || res.Status != ReserveOK {
		t.Fatalf("fallback 1 ReserveAdd: status=%v err=%v", res.Status, err)
	}

	// Before releasing Fallback 1's hold, Fallback 2 ($0.0006) does not fit.
	blocked, err := l.Reserve(ctx, org, holdID, fb2Micros, time.Minute, ReserveAdd)
	if err != nil || blocked.Status != ReserveInFlight {
		t.Fatalf("expected ReserveInFlight before release, got status=%v err=%v", blocked.Status, err)
	}

	// Budget refuses Fallback 1: ReleaseAdd gives back Fallback 1's $0.108.
	acct, err := l.ReleaseAdd(ctx, org, holdID, fb1Micros)
	if err != nil {
		t.Fatalf("ReleaseAdd: %v", err)
	}
	if acct.HeldMicros != primaryMicros {
		t.Fatalf("HeldMicros after ReleaseAdd = %d, want %d", acct.HeldMicros, primaryMicros)
	}

	// Fallback 2 ($0.0006) now fits and succeeds.
	res, err = l.Reserve(ctx, org, holdID, fb2Micros, time.Minute, ReserveAdd)
	if err != nil || res.Status != ReserveOK {
		t.Fatalf("fallback 2 ReserveAdd after release: status=%v err=%v", res.Status, err)
	}
	if res.Account.HeldMicros != primaryMicros+fb2Micros {
		t.Fatalf("HeldMicros with fallback 2 = %d, want %d", res.Account.HeldMicros, primaryMicros+fb2Micros)
	}

	// Settling at end of call releases the remaining hold and leaves exact balance.
	settle, err := l.Settle(ctx, org, holdID, Settlement{
		RequestID:    holdID,
		OrgID:        org,
		BilledMicros: settledMicros,
	})
	if err != nil {
		t.Fatalf("Settle: %v", err)
	}
	if settle.Account.HeldMicros != 0 {
		t.Fatalf("HeldMicros after Settle = %d, want 0", settle.Account.HeldMicros)
	}
	if settle.Account.SpentMicros != settledMicros {
		t.Fatalf("SpentMicros after Settle = %d, want %d", settle.Account.SpentMicros, settledMicros)
	}
	if got := settle.Account.AvailableMicros(); got != balanceMicros-settledMicros {
		t.Fatalf("AvailableMicros after Settle = %d, want %d", got, balanceMicros-settledMicros)
	}

	// ReleaseAdd after settlement is a safe no-op.
	after, err := l.ReleaseAdd(ctx, org, holdID, fb1Micros)
	if err != nil || after.HeldMicros != 0 || after.SpentMicros != settledMicros {
		t.Fatalf("ReleaseAdd after settle mutated state: acct=%+v err=%v", after, err)
	}
}
