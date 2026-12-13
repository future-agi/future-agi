package credits

import (
	"context"
	"testing"
)

func TestOrgCreditSyncMonotonicPushAndHoldSettle(t *testing.T) {
	ctx := context.Background()
	store := NewOrgCreditSyncStore(nil)

	snap, applied, err := store.ApplyGrantedPush(ctx, "org-2226", 10_000_000, 2)
	if err != nil || !applied || snap.AvailableMicros != 10_000_000 || snap.Version != 2 {
		t.Fatalf("unexpected initial push: snap=%+v applied=%v err=%v", snap, applied, err)
	}
	staleSnap, applied, err := store.ApplyGrantedPush(ctx, "org-2226", 1_000_000, 1)
	if err != nil || applied || staleSnap.GrantedMicros != 10_000_000 || staleSnap.Version != 2 {
		t.Fatalf("stale push regressed balance: snap=%+v applied=%v err=%v", staleSnap, applied, err)
	}
	ok, holdSnap := store.Hold(ctx, "org-2226", "h1", 2_500_000)
	if !ok || holdSnap.HeldMicros != 2_500_000 || holdSnap.AvailableMicros != 7_500_000 {
		t.Fatalf("hold failed: ok=%v snap=%+v", ok, holdSnap)
	}
	settled := store.Settle(ctx, "org-2226", "h1", 2_000_000)
	if settled.SpentMicros != 2_000_000 || settled.HeldMicros != 0 || settled.AvailableMicros != 8_000_000 {
		t.Fatalf("settle failed: snap=%+v", settled)
	}
}
