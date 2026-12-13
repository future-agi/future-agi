package budget

import (
	"context"
	"fmt"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestSharedBudgetHoldPreventsMultiReplicaOvershoot(t *testing.T) {
	ctx := context.Background()
	store := NewSharedBudgetHoldStore(nil)
	var admitted atomic.Int64
	var wg sync.WaitGroup
	for i := 0; i < 40; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			ok, err := store.AcquireHold(ctx, "org-1885", "2026-12", fmt.Sprintf("req-%d", i), 6.0, 10.0, time.Minute)
			if err != nil {
				t.Errorf("unexpected error: %v", err)
				return
			}
			if ok {
				admitted.Add(1)
			}
		}(i)
	}
	wg.Wait()
	if admitted.Load() != 1 {
		t.Fatalf("expected exactly 1 hold admitted ($6 under $10 cap), got %d", admitted.Load())
	}
	if err := store.ReleaseHold(ctx, "org-1885", "2026-12", "req-0", 0); err != nil {
		t.Fatalf("release error: %v", err)
	}
}
