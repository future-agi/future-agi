package redisstate

import (
	"fmt"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
)

// RED: N goroutines settling over-hold managed tool calls concurrently never
// make spent exceed granted. The clamp is inside the settle script, so each
// settle reads its room and adds to spent in one atomic step.
func TestManagedToolSettleClampIsAtomicAndHard(t *testing.T) {
	s, _, _ := managedTestStore(t)
	const n, hold, over, granted = 20, 5_000, 50_000, 100_000
	mustGrant(t, s, "org-cap", granted, 1, 0)
	for i := range n {
		res, err := s.Reserve(bg, "org-cap", fmt.Sprintf("h%d", i), hold, time.Minute, billing.ReserveNew)
		if err != nil || res.Status != billing.ReserveOK {
			t.Fatalf("reserve %d: %v %v", i, res.Status, err)
		}
	}
	var wg sync.WaitGroup
	var mu sync.Mutex
	clamped := 0
	for i := range n {
		wg.Add(1)
		go func() {
			defer wg.Done()
			id := fmt.Sprintf("h%d", i)
			rec := spendRecord("org-cap", id, over)
			rec.HoldMicros, rec.Product = hold, "tool"
			res, err := s.Settle(bg, "org-cap", id, rec)
			if err != nil {
				t.Errorf("settle %s: %v", id, err)
				return
			}
			if res.Clamped {
				mu.Lock()
				clamped++
				mu.Unlock()
			}
		}()
	}
	wg.Wait()
	a := mustAccount(t, s, "org-cap")
	if a.SpentMicros > granted {
		t.Fatalf("spent %d exceeds granted %d: the cap is not hard", a.SpentMicros, granted)
	}
	if a.SpentMicros != granted || a.HeldMicros != 0 {
		t.Fatalf("want spent=%d held=0, got spent=%d held=%d", granted, a.SpentMicros, a.HeldMicros)
	}
	if clamped != n {
		t.Fatalf("every over-cost settle is clamped: got %d of %d", clamped, n)
	}
}

// The cut is written on the outbox record: billed_micros is the clamp and
// platform_loss_micros carries the rest.
func TestManagedToolSettleClampWritesPlatformLoss(t *testing.T) {
	s, rdb, _ := managedTestStore(t)
	mustGrant(t, s, "org-loss", 10_000, 1, 0)
	if res, err := s.Reserve(bg, "org-loss", "h1", 4_000, time.Minute, billing.ReserveNew); err != nil || res.Status != billing.ReserveOK {
		t.Fatalf("reserve: %v %v", res.Status, err)
	}
	rec := spendRecord("org-loss", "h1", 25_000)
	rec.HoldMicros, rec.Product, rec.PlatformLossMicros = 4_000, "tool", 100
	if _, err := s.Settle(bg, "org-loss", "h1", rec); err != nil {
		t.Fatal(err)
	}
	msgs, err := rdb.XRange(bg, s.keys("org-loss").outbox, "-", "+").Result()
	if err != nil || len(msgs) != 1 {
		t.Fatalf("outbox: %v %v", msgs, err)
	}
	v := msgs[0].Values
	if v["billed_micros"] != "10000" || v["platform_loss_micros"] != "15100" {
		t.Fatalf("billed=%v loss=%v, want 10000 and 15100", v["billed_micros"], v["platform_loss_micros"])
	}
	if a := mustAccount(t, s, "org-loss"); a.SpentMicros != 10_000 {
		t.Fatalf("spent %d", a.SpentMicros)
	}
}

// A model spend keeps its allowed overshoot: only tool spends clamp.
func TestModelSettleStillOvershoots(t *testing.T) {
	s, _, _ := managedTestStore(t)
	mustGrant(t, s, "org-model", 10_000, 1, 0)
	if _, err := s.Reserve(bg, "org-model", "m1", 4_000, time.Minute, billing.ReserveNew); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Settle(bg, "org-model", "m1", spendRecord("org-model", "m1", 25_000)); err != nil {
		t.Fatal(err)
	}
	if a := mustAccount(t, s, "org-model"); a.SpentMicros != 25_000 {
		t.Fatalf("model spend must not clamp: spent %d", a.SpentMicros)
	}
}
