package credits

import (
	"context"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// fakeTTLKeyRedis simulates Redis managed-key TTL holds with controllable clock
// and injectable write failures.
type fakeTTLKeyRedis struct {
	mu         sync.Mutex
	now        time.Time
	balances   map[string]int64
	holds      map[string]map[string]ttlHoldEntry
	settled    map[string]map[string]bool
	failWrites bool
	available  bool
}

type ttlHoldEntry struct {
	amount    int64
	expiresAt time.Time
}

func newFakeTTLKeyRedis(keyID string, initial int64, now time.Time) *fakeTTLKeyRedis {
	return &fakeTTLKeyRedis{
		now:       now,
		balances:  map[string]int64{keyID: initial},
		holds:     map[string]map[string]ttlHoldEntry{},
		settled:   map[string]map[string]bool{},
		available: true,
	}
}

func (f *fakeTTLKeyRedis) sweepLocked(keyID string) {
	hm := f.holds[keyID]
	for hid, h := range hm {
		if !h.expiresAt.After(f.now) {
			f.balances[keyID] += h.amount
			delete(hm, hid)
		}
	}
}

func (f *fakeTTLKeyRedis) Available() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.available
}

func (f *fakeTTLKeyRedis) GetBalance(keyID string) (int64, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.available {
		return -1, false
	}
	f.sweepLocked(keyID)
	return f.balances[keyID], true
}

func (f *fakeTTLKeyRedis) DeductMicros(keyID string, amount int64) (int64, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.available || f.failWrites {
		return -1, false
	}
	if f.balances[keyID] <= 0 || f.balances[keyID] < amount {
		return -1, true
	}
	f.balances[keyID] -= amount
	return f.balances[keyID], true
}

func (f *fakeTTLKeyRedis) ForceDeductMicros(keyID string, amount int64) (int64, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.available || f.failWrites {
		return -1, false
	}
	f.balances[keyID] -= amount
	return f.balances[keyID], true
}

func (f *fakeTTLKeyRedis) ReserveMicros(keyID string, amount int64) (int64, bool) {
	return f.DeductMicros(keyID, amount)
}

func (f *fakeTTLKeyRedis) AddMicros(keyID string, amount int64) (int64, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.available || f.failWrites {
		return -1, false
	}
	f.balances[keyID] += amount
	return f.balances[keyID], true
}

func (f *fakeTTLKeyRedis) ReserveKeyHold(keyID, holdID string, amount int64, ttl time.Duration) (int64, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.available || f.failWrites {
		return -1, false
	}
	f.sweepLocked(keyID)
	if f.balances[keyID] <= 0 || f.balances[keyID] < amount {
		return -1, true
	}
	f.balances[keyID] -= amount
	if f.holds[keyID] == nil {
		f.holds[keyID] = map[string]ttlHoldEntry{}
	}
	f.holds[keyID][holdID] = ttlHoldEntry{amount: amount, expiresAt: f.now.Add(ttl)}
	return f.balances[keyID], true
}

func (f *fakeTTLKeyRedis) SeedBalance(string, int64) (seeded, answered bool) { return false, true }

func (f *fakeTTLKeyRedis) ReleaseKeyHold(keyID, holdID string) (int64, bool, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.available || f.failWrites {
		return -1, false, false
	}
	f.sweepLocked(keyID)
	if h, ok := f.holds[keyID][holdID]; ok {
		f.balances[keyID] += h.amount
		delete(f.holds[keyID], holdID)
	}
	return f.balances[keyID], true, true
}

func (f *fakeTTLKeyRedis) SettleKeyHold(keyID, holdID string, actual int64) (int64, bool, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.available || f.failWrites {
		return -1, false, false
	}
	f.sweepLocked(keyID)
	if f.settled[keyID] == nil {
		f.settled[keyID] = map[string]bool{}
	}
	if f.settled[keyID][holdID] {
		return f.balances[keyID], true, true
	}
	f.settled[keyID][holdID] = true
	var held int64
	if h, ok := f.holds[keyID][holdID]; ok {
		held = h.amount
		delete(f.holds[keyID], holdID)
	}
	f.balances[keyID] -= (actual - held)
	return f.balances[keyID], true, true
}

// legacyNonTTLKeyRedis implements only RedisCreditBackend + RedisKeyHoldBackend
// (not RedisTTLKeyHoldBackend) to test signed unrecorded refund reconciliation.
type legacyNonTTLKeyRedis struct {
	mu         sync.Mutex
	balance    int64
	failWrites bool
}

func (l *legacyNonTTLKeyRedis) Available() bool { return true }
func (l *legacyNonTTLKeyRedis) GetBalance(string) (int64, bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.balance, true
}
func (l *legacyNonTTLKeyRedis) DeductMicros(_ string, amt int64) (int64, bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.failWrites {
		return -1, false
	}
	if l.balance < amt {
		return -1, true
	}
	l.balance -= amt
	return l.balance, true
}
func (l *legacyNonTTLKeyRedis) ForceDeductMicros(_ string, amt int64) (int64, bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.failWrites {
		return -1, false
	}
	l.balance -= amt
	return l.balance, true
}
func (l *legacyNonTTLKeyRedis) ReserveMicros(k string, amt int64) (int64, bool) {
	return l.DeductMicros(k, amt)
}
func (l *legacyNonTTLKeyRedis) AddMicros(_ string, amt int64) (int64, bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.failWrites {
		return -1, false
	}
	l.balance += amt
	return l.balance, true
}

func TestWave2_P1_02_ManagedKeyTTLHoldsReclaimedOnPodCrash(t *testing.T) {
	cfg := config.AuthConfig{
		Enabled: true,
		Keys: []config.AuthKeyConfig{
			{Name: "k1", Key: "sk-agentcc-ttl-1", KeyType: "managed", CreditBalance: 0.10},
		},
	}
	ks := auth.NewKeyStore(cfg)
	managed := findKey(ks, "managed")

	now := time.Date(2026, 12, 6, 10, 0, 0, 0, time.UTC)
	redisBackend := newFakeTTLKeyRedis(managed.ID, 100_000, now)

	p := New(true, ks)
	p.SetRedisCredit(redisBackend)
	p.SetKeyHoldTTL(30 * time.Second)
	p.SetPrices(fixedPriceLookup(models.PriceCard{Completion: 0.00002}))

	// Place a $0.05 hold (2500 max tokens * $20/M = 50,000 micros), then simulate pod crash (never call finalizer/release!).
	maxTok := 2500
	rc := makeRC(managed.ID, "managed")
	rc.Model = "gpt-test"
	rc.Request = &models.ChatCompletionRequest{Model: "gpt-test", MaxTokens: &maxTok}
	if res := p.ProcessRequest(context.Background(), rc); res.Action != pipeline.Continue {
		t.Fatalf("expected reserve to succeed, got %+v", res.Error)
	}
	if bal, _ := redisBackend.GetBalance(managed.ID); bal != 50_000 {
		t.Fatalf("expected 50,000 remaining while hold active, got %d", bal)
	}

	// Advance clock past TTL (simulating pod crash where releaseKeyHold never ran).
	redisBackend.mu.Lock()
	redisBackend.now = now.Add(31 * time.Second)
	redisBackend.mu.Unlock()

	if bal, _ := redisBackend.GetBalance(managed.ID); bal != 100_000 {
		t.Fatalf("P1-02 TTL leak: expected full 100,000 micros reclaimed after hold TTL expiry, got %d", bal)
	}
}

func TestWave2_P1_02_TransientRedisFailureNeverDropsUnusedHoldRefund(t *testing.T) {
	cfg := config.AuthConfig{
		Enabled: true,
		Keys: []config.AuthKeyConfig{
			{Name: "k2", Key: "sk-agentcc-refund-2", KeyType: "managed", CreditBalance: 0.10},
		},
	}
	ks := auth.NewKeyStore(cfg)
	managed := findKey(ks, "managed")

	legacy := &legacyNonTTLKeyRedis{balance: 100_000}
	p := New(true, ks)
	p.SetRedisCredit(legacy)
	p.SetPrices(fixedPriceLookup(models.PriceCard{Completion: 0.00002}))

	maxTok := 2500 // $0.05 = 50,000 micros hold
	rc := makeRC(managed.ID, "managed")
	rc.Model = "gpt-test"
	rc.Request = &models.ChatCompletionRequest{Model: "gpt-test", MaxTokens: &maxTok}
	if res := p.ProcessRequest(context.Background(), rc); res.Action != pipeline.Continue {
		t.Fatalf("expected reserve to succeed, got %+v", res.Error)
	}

	// Inject Redis write outage during settlement where actual cost is $0.01 (refund = $0.04 = 40,000 micros).
	legacy.mu.Lock()
	legacy.failWrites = true
	legacy.mu.Unlock()

	rc.Metadata["cost"] = "0.010000"
	p.ProcessResponse(context.Background(), rc)

	// Redis recovers; next request flushes pending refund BEFORE reading balance.
	legacy.mu.Lock()
	legacy.failWrites = false
	legacy.mu.Unlock()

	p.flushUnrecorded(managed.ID)
	if bal, _ := legacy.GetBalance(managed.ID); bal != 90_000 {
		t.Fatalf("P1-02 refund loss: expected 90,000 micros ($0.10 - $0.01) after Redis recovery, got %d", bal)
	}
}
