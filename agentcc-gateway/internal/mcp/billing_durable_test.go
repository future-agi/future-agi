package mcp

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type flakyLedger struct {
	mu         sync.Mutex
	failSettle atomic.Bool
	failVoid   atomic.Bool
	settled    map[string]int64
	voided     map[string]bool
	voidCalls  atomic.Int32
}

func newFlakyLedger() *flakyLedger {
	return &flakyLedger{
		settled: make(map[string]int64),
		voided:  make(map[string]bool),
	}
}

func (f *flakyLedger) Settle(_ context.Context, _ string, holdID string, billedMicros int64) error {
	if f.failSettle.Load() {
		return errors.New("redis down at settle")
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.settled[holdID] = billedMicros
	return nil
}

func (f *flakyLedger) Void(_ context.Context, _ string, holdID string) error {
	f.voidCalls.Add(1)
	if f.failVoid.Load() {
		return errors.New("redis down at void")
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.voided[holdID] = true
	return nil
}

func TestDurableOutboxSurvivesReplicaRestartAndRetriesVoid(t *testing.T) {
	ctx := context.Background()
	sharedStore := NewMemoryOutboxStore()
	ledger := newFlakyLedger()

	r1 := NewDurableBillingOutbox(ledger, sharedStore, nil)
	ledger.failSettle.Store(true)
	ledger.failVoid.Store(true)

	if err := r1.SettleOrQueue(ctx, PendingBillingOp{
		HoldID: "hold-s1", OrgID: "org-1", BilledMicros: 15000, Units: 3,
	}); err == nil {
		t.Fatalf("expected settle error when ledger down")
	}
	if err := r1.VoidOrQueue(ctx, PendingBillingOp{
		HoldID: "hold-v1", OrgID: "org-1",
	}); err == nil {
		t.Fatalf("expected void error when ledger down")
	}

	// Simulate replica restart (brand new DurableBillingOutbox pointing at sharedStore)
	r2 := NewDurableBillingOutbox(ledger, sharedStore, nil)
	ledger.failSettle.Store(false)
	ledger.failVoid.Store(false)

	rem, err := r2.FlushPending(ctx, 100)
	if err != nil || rem != 0 {
		t.Fatalf("expected 0 remaining after restart flush, got rem=%d err=%v", rem, err)
	}
	if got := ledger.settled["hold-s1"]; got != 15000 {
		t.Fatalf("expected settled hold-s1=15000 after restart recovery, got %d", got)
	}
	if !ledger.voided["hold-v1"] {
		t.Fatalf("expected hold-v1 to be voided after retry")
	}
	if ledger.voidCalls.Load() < 2 {
		t.Fatalf("expected Void to be retried (>=2 calls), got %d", ledger.voidCalls.Load())
	}
}

func TestSharedKeyBudgetPreventsTwoReplicaOvershoot(t *testing.T) {
	ctx := context.Background()
	shared := NewSharedKeyBudgetStore(nil)
	var admitted atomic.Int64
	var wg sync.WaitGroup
	for i := 0; i < 50; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			ok, err := shared.Reserve(ctx, "org-kb:key-1:daily", fmt.Sprintf("hold-%d", i), 6000, 10000, time.Minute)
			if err != nil {
				t.Errorf("unexpected reserve error: %v", err)
				return
			}
			if ok {
				admitted.Add(6000)
			}
		}(i)
	}
	wg.Wait()
	if admitted.Load() > 10000 || admitted.Load() != 6000 {
		t.Fatalf("two-replica key budget admitted=%d, want 6000 (<=10000)", admitted.Load())
	}
}
