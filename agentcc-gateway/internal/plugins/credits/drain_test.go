package credits

import (
	"context"
	"sync"
	"testing"
	"time"
)

type drainTestTTLRedis struct {
	mu          sync.Mutex
	available   bool
	failWrites  bool
	balance     int64
	holds       map[string]int64
	releasedIDs []string
	settledIDs  []string
}

func (f *drainTestTTLRedis) Available() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.available
}
func (f *drainTestTTLRedis) GetBalance(string) (int64, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.available {
		return -1, false
	}
	return f.balance, true
}
func (f *drainTestTTLRedis) DeductMicros(_ string, amt int64) (int64, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.available || f.failWrites {
		return -1, false
	}
	f.balance -= amt
	return f.balance, true
}
func (f *drainTestTTLRedis) ForceDeductMicros(id string, amt int64) (int64, bool) {
	return f.DeductMicros(id, amt)
}
func (f *drainTestTTLRedis) ReserveKeyHold(_ string, holdID string, amt int64, _ time.Duration) (int64, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.available || f.failWrites || f.balance < amt {
		return -1, false
	}
	f.balance -= amt
	f.holds[holdID] = amt
	return f.balance, true
}
func (f *drainTestTTLRedis) SeedBalance(string, int64) (seeded, answered bool) { return false, true }
func (f *drainTestTTLRedis) ReleaseKeyHold(_ string, holdID string) (int64, bool, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.available || f.failWrites {
		return -1, false, false
	}
	if held, ok := f.holds[holdID]; ok {
		f.balance += held
		delete(f.holds, holdID)
	}
	f.releasedIDs = append(f.releasedIDs, holdID)
	return f.balance, true, true
}
func (f *drainTestTTLRedis) SettleKeyHold(_ string, holdID string, actual int64) (int64, bool, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.available || f.failWrites {
		return -1, false, false
	}
	held := f.holds[holdID]
	delete(f.holds, holdID)
	f.balance -= actual - held
	f.settledIDs = append(f.settledIDs, holdID)
	return f.balance, true, true
}

func TestPluginDrain_FlushesUnrecordedAndPendingTTLOps(t *testing.T) {
	ks := newKeyStore()
	managed := findKey(ks, "managed")
	p := New(true, ks)

	store := &drainTestTTLRedis{
		available:  true,
		failWrites: true,
		balance:    1_000_000,
		holds:      map[string]int64{"hold-rel": 50_000, "hold-settle": 80_000},
	}
	p.SetRedisCredit(store)

	// Queue buffered state that accumulated while Redis was refusing writes.
	p.addUnrecorded(managed.ID, 120_000)
	state := p.keyHoldStateFor(managed.ID)
	state.mu.Lock()
	state.pendingTTLReleases = append(state.pendingTTLReleases, "hold-rel")
	state.pendingTTLSettles = append(state.pendingTTLSettles, pendingKeySettle{
		holdID:       "hold-settle",
		actualMicros: 30_000,
	})
	state.mu.Unlock()

	// Redis recovers before pod shutdown drain runs.
	store.mu.Lock()
	store.failWrites = false
	store.mu.Unlock()

	summary := p.Drain(context.Background())
	if summary.TimedOut {
		t.Fatalf("Drain unexpectedly timed out: %+v", summary)
	}
	if summary.KeysAttempted != 1 {
		t.Fatalf("KeysAttempted = %d, want 1", summary.KeysAttempted)
	}
	if summary.UnrecordedFlushed != 1 || summary.UnrecordedRemaining != 0 {
		t.Fatalf("unrecorded counts = flushed:%d remaining:%d, want 1/0", summary.UnrecordedFlushed, summary.UnrecordedRemaining)
	}
	if summary.PendingTTLReleasesFlushed != 1 || summary.PendingTTLReleasesRemaining != 0 {
		t.Fatalf("ttl release counts = flushed:%d remaining:%d, want 1/0", summary.PendingTTLReleasesFlushed, summary.PendingTTLReleasesRemaining)
	}
	if summary.PendingTTLSettlesFlushed != 1 || summary.PendingTTLSettlesRemaining != 0 {
		t.Fatalf("ttl settle counts = flushed:%d remaining:%d, want 1/0", summary.PendingTTLSettlesFlushed, summary.PendingTTLSettlesRemaining)
	}

	// Expected balance: 1_000_000 + 50_000 (release) + 50_000 (settle refund 80k-30k) - 120_000 (unrecorded) = 980_000.
	store.mu.Lock()
	gotBal := store.balance
	store.mu.Unlock()
	if gotBal != 980_000 {
		t.Fatalf("post-drain Redis balance = %d, want 980000", gotBal)
	}
}

func TestPluginDrain_RespectsCancelledContext(t *testing.T) {
	ks := newKeyStore()
	managed := findKey(ks, "managed")
	p := New(true, ks)
	p.addUnrecorded(managed.ID, 25_000)

	ctx, cancel := context.WithCancel(context.Background())
	cancel()

	summary := p.Drain(ctx)
	if !summary.TimedOut {
		t.Fatalf("expected TimedOut=true on cancelled context, got %+v", summary)
	}
	if summary.UnrecordedRemaining != 1 {
		t.Fatalf("UnrecordedRemaining = %d, want 1", summary.UnrecordedRemaining)
	}
}
