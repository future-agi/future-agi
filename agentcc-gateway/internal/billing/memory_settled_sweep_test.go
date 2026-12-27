package billing

import (
	"context"
	"fmt"
	"testing"
	"time"
)

func TestMemoryLedgerSweepEvictsExpiredSettledMarkers(t *testing.T) {
	l := NewMemoryLedger()
	now := time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)
	l.now = func() time.Time { return now }

	ctx := context.Background()
	if _, err := l.Grant(ctx, "org-1", GrantPush{GrantedTotalMicros: 10_000_000, Version: 1}); err != nil {
		t.Fatal(err)
	}
	if _, err := l.Reserve(ctx, "org-1", "hold-old", 1000, time.Minute, ReserveNew); err != nil {
		t.Fatal(err)
	}
	if _, err := l.Settle(ctx, "org-1", "hold-old", Settlement{BilledMicros: 500, LateID: "late-old"}); err != nil {
		t.Fatal(err)
	}

	now = now.Add(SettledMarkerTTL - time.Hour)
	if _, err := l.Reserve(ctx, "org-1", "hold-fresh", 1000, time.Minute, ReserveNew); err != nil {
		t.Fatal(err)
	}
	if _, err := l.Settle(ctx, "org-1", "hold-fresh", Settlement{BilledMicros: 500, LateID: "late-fresh"}); err != nil {
		t.Fatal(err)
	}

	// Advance past hold-old's SettledMarkerTTL while hold-fresh is still live.
	now = now.Add(2 * time.Hour)
	if _, err := l.Reserve(ctx, "org-1", "hold-trigger", 1000, time.Minute, ReserveNew); err != nil {
		t.Fatal(err)
	}

	l.mu.Lock()
	o := l.orgs["org-1"]
	_, oldSettled := o.settled["hold-old"]
	_, oldLate := o.late["hold-old"]
	_, freshSettled := o.settled["hold-fresh"]
	_, freshLate := o.late["hold-fresh"]
	l.mu.Unlock()

	if oldSettled || oldLate {
		t.Fatalf("expired settled marker was not evicted: settled=%v late=%v", oldSettled, oldLate)
	}
	if !freshSettled || !freshLate {
		t.Fatalf("active settled marker was unexpectedly evicted: settled=%v late=%v", freshSettled, freshLate)
	}
}

func TestMemoryLedgerSweepSettledBoundsMapGrowth(t *testing.T) {
	l := NewMemoryLedger()
	base := time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)
	o := l.org("org-cap")
	for i := 0; i < 10; i++ {
		id := fmt.Sprintf("h-%02d", i)
		o.settled[id] = base.Add(time.Duration(i+1) * time.Minute)
		o.late[id] = "late-" + id
	}

	o.sweepSettled(base, 4)

	if len(o.settled) != 4 || len(o.late) != 4 {
		t.Fatalf("settled=%d late=%d, want 4", len(o.settled), len(o.late))
	}
	for i := 0; i < 6; i++ {
		id := fmt.Sprintf("h-%02d", i)
		if _, ok := o.settled[id]; ok {
			t.Fatalf("oldest marker %s should have been evicted", id)
		}
	}
	for i := 6; i < 10; i++ {
		id := fmt.Sprintf("h-%02d", i)
		if _, ok := o.settled[id]; !ok {
			t.Fatalf("newest marker %s should have been kept", id)
		}
	}
}
