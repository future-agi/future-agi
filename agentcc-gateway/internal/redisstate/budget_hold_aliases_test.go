package redisstate

import (
	"context"
	"fmt"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestReserveHoldCountsLegacyModelAliases(t *testing.T) {
	t.Run("legacy spend blocks concurrent overrun across replicas", func(t *testing.T) {
		for _, admitLone := range []bool{true, false} {
			name := "strict"
			if admitLone {
				name = "admit_lone"
			}
			t.Run(name, func(t *testing.T) {
				r := newRollingBudget(t)
				if _, ok := r.store.RecordSpend("org", "key", "k", "daily", "my-connection/m1", 4.0); !ok {
					t.Fatal("seed legacy spend failed")
				}

				start := make(chan struct{})
				var admitted atomic.Int32
				var wg sync.WaitGroup
				for i := 0; i < 8; i++ {
					wg.Add(1)
					go func(idx int) {
						defer wg.Done()
						<-start
						_, allowed, ok := r.store.ReserveHold(
							"org", "key", "k", "daily", "m1", fmt.Sprintf("h-%d", idx),
							0.6, 100, 5.0, time.Minute, admitLone, "my-connection/m1",
						)
						if !ok {
							t.Errorf("ReserveHold failed")
							return
						}
						if allowed {
							admitted.Add(1)
						}
					}(i)
				}
				close(start)
				wg.Wait()
				if got := admitted.Load(); got != 1 {
					t.Fatalf("admitted %d concurrent $0.60 holds against $4.00 legacy spend and $5.00 limit, want 1", got)
				}
			})
		}
	})

	t.Run("combines canonical and multiple legacy aliases without double counting", func(t *testing.T) {
		r := newRollingBudget(t)
		for _, entry := range []struct {
			model string
			cost  float64
		}{
			{"m1", 1.5},
			{"my-connection/m1", 2.5},
			{"My-Connection/m1", 0.5},
		} {
			if _, ok := r.store.RecordSpend("org", "key", "k", "daily", entry.model, entry.cost); !ok {
				t.Fatalf("seed %s failed", entry.model)
			}
		}

		// Pass canonical and duplicate aliases intentionally: total spend must be $4.50, not higher.
		aliases := []string{"", "m1", "my-connection/m1", "my-connection/m1", "My-Connection/m1"}
		if _, allowed, ok := r.store.ReserveHold("org", "key", "k", "daily", "m1", "h1", 0.51, 100, 5.0, time.Minute, false, aliases...); !ok || allowed {
			t.Fatalf("ReserveHold($0.51 against $4.50/$5.00) = allowed:%v ok:%v, want false/true", allowed, ok)
		}
		if _, allowed, ok := r.store.ReserveHold("org", "key", "k", "daily", "m1", "h1", 0.50, 100, 5.0, time.Minute, false, aliases...); !ok || !allowed {
			t.Fatalf("ReserveHold($0.50 against $4.50/$5.00) = allowed:%v ok:%v, want true/true", allowed, ok)
		}
		// Replacing own hold id with the same $0.50 must still succeed and not double-subtract.
		if _, allowed, ok := r.store.ReserveHold("org", "key", "k", "daily", "m1", "h1", 0.50, 100, 5.0, time.Minute, false, aliases...); !ok || !allowed {
			t.Fatalf("replace own hold = allowed:%v ok:%v, want true/true", allowed, ok)
		}
		if _, allowed, ok := r.store.ReserveHold("org", "key", "k", "daily", "m1", "h2", 0.01, 100, 5.0, time.Minute, true, aliases...); !ok || allowed {
			t.Fatalf("second hold after limit full = allowed:%v ok:%v, want false/true", allowed, ok)
		}
	})

	t.Run("counts active holds placed by an old replica under legacy prefixed field", func(t *testing.T) {
		r := newRollingBudget(t)
		if _, ok := r.store.RecordSpend("org", "key", "k", "daily", "my-connection/m1", 4.0); !ok {
			t.Fatal("seed legacy spend failed")
		}
		now := time.Now()
		// Old replica places a $0.60 hold under legacy "model:my-connection/m1".
		if res := r.run(oldReserveHold, r.keys(), "old-1", usdToMicros(0.6), usdToMicros(100), "model:my-connection/m1", usdToMicros(5.0),
			now.Add(time.Minute).UnixMilli(), now.UnixMilli(), 600); res < 0 {
			t.Fatalf("old replica hold failed: %d", res)
		}
		// New replica targeting canonical "m1" with alias must refuse $0.60 and admit $0.40.
		if _, allowed, ok := r.store.ReserveHold("org", "key", "k", "daily", "m1", "new-1", 0.6, 100, 5.0, time.Minute, true, "my-connection/m1"); !ok || allowed {
			t.Fatalf("new replica $0.60 next to old legacy hold = allowed:%v ok:%v, want false/true", allowed, ok)
		}
		if _, allowed, ok := r.store.ReserveHold("org", "key", "k", "daily", "m1", "new-2", 0.4, 100, 5.0, time.Minute, true, "my-connection/m1"); !ok || !allowed {
			t.Fatalf("new replica $0.40 fitting next to old legacy hold = allowed:%v ok:%v, want true/true", allowed, ok)
		}
		// Release new-2 and old-1; held counters must return to zero.
		r.store.ReleaseHold("org", "key", "k", "daily", "m1", "new-2")
		r.oldRelease("old-1")
		for _, field := range []string{"total", "model:m1", "model:my-connection/m1"} {
			got, err := r.rdb.HGet(context.Background(), r.keys()[3], field).Int64()
			if err != nil {
				t.Fatalf("HGet %s: %v", field, err)
			}
			if got != 0 {
				t.Fatalf("held %s = %d micros after release, want 0", field, got)
			}
		}
	})
}
