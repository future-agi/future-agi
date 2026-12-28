package credits

import (
	"context"
	"log/slog"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

type stubBalancePointsBackend struct {
	balances       map[string]int64
	seedAnswered   bool
	seededCalls    map[string]int64
	reserveOverride func(keyID, holdID string, amount int64) (int64, bool)
}

func newStubBalancePointsBackend() *stubBalancePointsBackend {
	return &stubBalancePointsBackend{
		balances:     make(map[string]int64),
		seedAnswered: true,
		seededCalls:  make(map[string]int64),
	}
}

func (s *stubBalancePointsBackend) Available() bool { return true }

func (s *stubBalancePointsBackend) DeductMicros(string, int64) (int64, bool)      { return -1, false }
func (s *stubBalancePointsBackend) ForceDeductMicros(string, int64) (int64, bool) { return -1, false }
func (s *stubBalancePointsBackend) GetBalance(keyID string) (int64, bool) {
	b, ok := s.balances[keyID]
	return b, ok
}

func (s *stubBalancePointsBackend) LookupBalance(keyID string) (int64, bool, error) {
	b, ok := s.balances[keyID]
	return b, ok, nil
}

func (s *stubBalancePointsBackend) SeedBalance(keyID string, micros int64) (bool, bool) {
	if !s.seedAnswered {
		return false, false
	}
	s.seededCalls[keyID] = micros
	if _, exists := s.balances[keyID]; exists {
		return false, true
	}
	s.balances[keyID] = micros
	return true, true
}

func (s *stubBalancePointsBackend) ReserveKeyHold(keyID, holdID string, amount int64, _ time.Duration) (int64, bool) {
	if s.reserveOverride != nil {
		return s.reserveOverride(keyID, holdID, amount)
	}
	b, ok := s.balances[keyID]
	if !ok {
		return keyHoldBalanceAbsent, true
	}
	if b <= 0 || b < amount {
		return -1, true
	}
	s.balances[keyID] = b - amount
	return s.balances[keyID], true
}

func (s *stubBalancePointsBackend) SettleKeyHold(keyID, _ string, _ int64) (int64, bool, bool) {
	b, ok := s.balances[keyID]
	return b, ok, true
}

func (s *stubBalancePointsBackend) ReleaseKeyHold(keyID, _ string) (int64, bool, bool) {
	b, ok := s.balances[keyID]
	return b, ok, true
}

func newManagedKeyStoreForTest(creditBalance float64) (*auth.KeyStore, *auth.APIKey) {
	ks := auth.NewKeyStore(config.AuthConfig{
		Enabled: true,
		Keys: []config.AuthKeyConfig{{
			Name:          "prepaid",
			Key:           "sk-synthetic-prepaid",
			Owner:         "synthetic-user",
			KeyType:       "managed",
			CreditBalance: creditBalance,
		}},
	})
	keys := ks.List()
	return ks, keys[0]
}

func managedRC(keyID string) *models.RequestContext {
	rc := models.AcquireRequestContext()
	rc.RequestID = "req-balance-points"
	rc.Metadata["key_type"] = "managed"
	rc.Metadata["auth_key_id"] = keyID
	rc.Billing.HoldMicros = 100
	return rc
}

func TestReserveKeyHoldAbsentBalanceReturns503(t *testing.T) {
	ks, key := newManagedKeyStoreForTest(10.0)
	backend := newStubBalancePointsBackend()
	backend.balances[key.ID] = 10_000_000
	backend.reserveOverride = func(string, string, int64) (int64, bool) {
		return keyHoldBalanceAbsent, true
	}

	p := New(true, ks)
	p.SetRedisCredit(backend)

	rc := managedRC(key.ID)
	defer rc.Release()

	res := p.checkKeyBalance(context.Background(), rc)
	if res.Error == nil || res.Error.Status != http.StatusServiceUnavailable || res.Error.Type != "credit_state_unavailable" {
		t.Fatalf("got %+v, want 503 credit_state_unavailable when balance disappears before hold", res.Error)
	}
}

func TestSeedKeyBalancesSeedsZeroCreditBalance(t *testing.T) {
	ks, key := newManagedKeyStoreForTest(0)
	backend := newStubBalancePointsBackend()

	p := New(true, ks)
	p.SetRedisCredit(backend)
	p.SeedKeyBalances()

	if got, ok := backend.seededCalls[key.ID]; !ok || got != 0 {
		t.Fatalf("SeedBalance calls = %v, want key %q seeded with 0", backend.seededCalls, key.ID)
	}

	rc := managedRC(key.ID)
	defer rc.Release()

	res := p.checkKeyBalance(context.Background(), rc)
	if res.Error == nil || res.Error.Status != http.StatusPaymentRequired || res.Error.Code != "payment_required" {
		t.Fatalf("got %+v, want 402 payment_required for managed key with zero credit_balance", res.Error)
	}
}

func TestSeedKeyBalancesLogsPerKeyWhenStoreUnanswered(t *testing.T) {
	ks, key := newManagedKeyStoreForTest(5.0)
	backend := newStubBalancePointsBackend()
	backend.seedAnswered = false

	buf, old := &lockedBuffer{}, slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(buf, nil)))
	t.Cleanup(func() { slog.SetDefault(old) })

	p := New(true, ks)
	p.SetRedisCredit(backend)
	p.SeedKeyBalances()

	state := p.keyHoldStateFor(key.ID)
	state.mu.Lock()
	owed := state.owedSeed
	state.mu.Unlock()
	if !owed {
		t.Fatalf("expected owedSeed=true when store did not answer at startup")
	}
	if !strings.Contains(buf.String(), "key_id="+key.ID) {
		t.Fatalf("expected per-key warning containing key_id=%s, got logs: %s", key.ID, buf.String())
	}
}

func TestPendingKeyQueuesAreBounded(t *testing.T) {
	ks, key := newManagedKeyStoreForTest(10.0)
	backend := newStubBalancePointsBackend()
	backend.balances[key.ID] = 10_000_000

	p := New(true, ks)
	p.SetRedisCredit(backend)

	state := p.keyHoldStateFor(key.ID)
	state.mu.Lock()
	for i := 0; i < maxPendingKeyQueue+5; i++ {
		state.enqueueRelease(key.ID, "rel")
		state.enqueueSettle(key.ID, pendingKeySettle{holdID: "settle", actualMicros: 1})
	}
	relLen := len(state.pendingTTLReleases)
	setLen := len(state.pendingTTLSettles)
	state.mu.Unlock()

	if relLen != maxPendingKeyQueue {
		t.Fatalf("pendingTTLReleases len = %d, want %d", relLen, maxPendingKeyQueue)
	}
	if setLen != maxPendingKeyQueue {
		t.Fatalf("pendingTTLSettles len = %d, want %d", setLen, maxPendingKeyQueue)
	}

	rc := managedRC(key.ID)
	defer rc.Release()
	res := p.checkKeyBalance(context.Background(), rc)
	if res.Error == nil || res.Error.Status != http.StatusServiceUnavailable {
		t.Fatalf("checkKeyBalance with full pending settle queue: got %+v, want 503", res.Error)
	}
}
