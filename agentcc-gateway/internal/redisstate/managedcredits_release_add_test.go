package redisstate

import (
	"context"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
)

func TestManagedCreditStore_ReleaseAddFreesSkippedFallbackHoldForNextFallback(t *testing.T) {
	s, _, _ := managedTestStore(t)
	ctx := context.Background()
	const (
		org           = "org-redis-fallback-release"
		holdID        = "req-redis-fallback-release"
		balanceMicros = 151_000 // $0.151
		primaryMicros = 43_000  // $0.043
		fb1Micros     = 108_000 // $0.108
		fb2Micros     = 600     // $0.0006
		settledMicros = 600
	)
	if _, err := s.Grant(ctx, org, billing.GrantPush{GrantedTotalMicros: balanceMicros, Version: 1}); err != nil {
		t.Fatalf("Grant: %v", err)
	}

	res, err := s.Reserve(ctx, org, holdID, primaryMicros, time.Minute, billing.ReserveNew)
	if err != nil || res.Status != billing.ReserveOK {
		t.Fatalf("primary Reserve: status=%v err=%v", res.Status, err)
	}
	res, err = s.Reserve(ctx, org, holdID, fb1Micros, time.Minute, billing.ReserveAdd)
	if err != nil || res.Status != billing.ReserveOK {
		t.Fatalf("fallback 1 ReserveAdd: status=%v err=%v", res.Status, err)
	}

	blocked, err := s.Reserve(ctx, org, holdID, fb2Micros, time.Minute, billing.ReserveAdd)
	if err != nil || blocked.Status != billing.ReserveInFlight {
		t.Fatalf("expected ReserveInFlight before release, got status=%v err=%v", blocked.Status, err)
	}

	acct, err := s.ReleaseAdd(ctx, org, holdID, fb1Micros)
	if err != nil {
		t.Fatalf("ReleaseAdd: %v", err)
	}
	if acct.HeldMicros != primaryMicros {
		t.Fatalf("HeldMicros after ReleaseAdd = %d, want %d", acct.HeldMicros, primaryMicros)
	}

	res, err = s.Reserve(ctx, org, holdID, fb2Micros, time.Minute, billing.ReserveAdd)
	if err != nil || res.Status != billing.ReserveOK {
		t.Fatalf("fallback 2 ReserveAdd after release: status=%v err=%v", res.Status, err)
	}
	if res.Account.HeldMicros != primaryMicros+fb2Micros {
		t.Fatalf("HeldMicros with fallback 2 = %d, want %d", res.Account.HeldMicros, primaryMicros+fb2Micros)
	}

	settle, err := s.Settle(ctx, org, holdID, billing.Settlement{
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
}
