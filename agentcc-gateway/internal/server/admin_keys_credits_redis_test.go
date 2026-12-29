package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

type fakeSharedKeyCreditStore struct {
	mu          sync.Mutex
	balances    map[string]int64
	seen        map[string]int64
	unavailable bool
}

func newFakeSharedKeyCreditStore() *fakeSharedKeyCreditStore {
	return &fakeSharedKeyCreditStore{
		balances: make(map[string]int64),
		seen:     make(map[string]int64),
	}
}

func (f *fakeSharedKeyCreditStore) LookupBalance(keyID string) (int64, bool, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.unavailable {
		return 0, false, redisstate.ErrCreditStoreUnavailable
	}
	balance, exists := f.balances[keyID]
	return balance, exists, nil
}

func (f *fakeSharedKeyCreditStore) TopUpMicros(_ context.Context, keyID string, amount int64, idempotencyKey string) (int64, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.unavailable {
		return 0, redisstate.ErrCreditStoreUnavailable
	}
	if idempotencyKey != "" {
		if prev, ok := f.seen[keyID+":"+idempotencyKey]; ok {
			return prev, nil
		}
	}
	cur, exists := f.balances[keyID]
	if !exists {
		return 0, redisstate.ErrBalanceAbsent
	}
	next := cur + amount
	f.balances[keyID] = next
	if idempotencyKey != "" {
		f.seen[keyID+":"+idempotencyKey] = next
	}
	return next, nil
}

func TestAddCredits_UsesSharedRedisCreditStoreAndIdempotency(t *testing.T) {
	ks := auth.NewKeyStore(config.AuthConfig{
		Keys: []config.AuthKeyConfig{
			{
				Name:          "prepaid",
				Key:           "sk-prepaid-1",
				KeyType:       "managed",
				CreditBalance: 1.0,
			},
		},
	}, false)
	keys := ks.List()
	if len(keys) != 1 {
		t.Fatalf("expected 1 key, got %d", len(keys))
	}
	keyID := keys[0].ID

	store := newFakeSharedKeyCreditStore()
	store.balances[keyID] = auth.USDToMicros(1.0)

	h := NewKeyHandlers(ks, "admin-secret")
	h.SetCreditStore(store)

	postTopUp := func(body string, idemKey string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/-/keys/"+keyID+"/credits?key_id="+keyID, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer admin-secret")
		if idemKey != "" {
			req.Header.Set("Idempotency-Key", idemKey)
		}
		w := httptest.NewRecorder()
		h.AddCredits(w, req)
		return w
	}

	// First top-up updates shared store and local key mirror.
	w1 := postTopUp(`{"amount":5.0}`, "topup-1")
	if w1.Code != http.StatusOK {
		t.Fatalf("first top-up status = %d, body = %s", w1.Code, w1.Body.String())
	}
	var resp1 struct {
		CreditBalance float64 `json:"credit_balance"`
	}
	if err := json.Unmarshal(w1.Body.Bytes(), &resp1); err != nil {
		t.Fatalf("decode response: %v", err)
	}
	if resp1.CreditBalance != 6.0 {
		t.Fatalf("credit_balance = %v, want 6.0", resp1.CreditBalance)
	}
	if got := store.balances[keyID]; got != auth.USDToMicros(6.0) {
		t.Fatalf("shared balance = %d, want %d", got, auth.USDToMicros(6.0))
	}

	// Retry with the same Idempotency-Key returns 200 with the same balance without crediting twice.
	w2 := postTopUp(`{"amount":5.0}`, "topup-1")
	if w2.Code != http.StatusOK {
		t.Fatalf("retry top-up status = %d, body = %s", w2.Code, w2.Body.String())
	}
	if got := store.balances[keyID]; got != auth.USDToMicros(6.0) {
		t.Fatalf("shared balance after retry = %d, want %d", got, auth.USDToMicros(6.0))
	}

	// Missing Redis balance must NOT return 200 and must NOT mutate local balance.
	delete(store.balances, keyID)
	w3 := postTopUp(`{"amount":2.0}`, "topup-2")
	if w3.Code == http.StatusOK {
		t.Fatalf("absent balance returned 200, want error: %s", w3.Body.String())
	}
	if got := ks.Get(keyID).BalanceMicros(); got != auth.USDToMicros(6.0) {
		t.Fatalf("local balance changed on absent Redis balance: got %d", got)
	}

	// Unavailable Redis must NOT return 200.
	store.unavailable = true
	w4 := postTopUp(`{"amount":2.0}`, "topup-3")
	if w4.Code == http.StatusOK {
		t.Fatalf("unavailable Redis returned 200, want error: %s", w4.Body.String())
	}
}

func TestGetKeyReportsSharedCreditBalance(t *testing.T) {
	ks := auth.NewKeyStore(config.AuthConfig{
		Keys: []config.AuthKeyConfig{
			{
				Name:          "prepaid",
				Key:           "sk-prepaid-report",
				KeyType:       "managed",
				CreditBalance: 1.0,
			},
		},
	}, false)
	keys := ks.List()
	if len(keys) != 1 {
		t.Fatalf("expected 1 key, got %d", len(keys))
	}
	keyID := keys[0].ID
	store := newFakeSharedKeyCreditStore()
	store.balances[keyID] = auth.USDToMicros(0.40)

	h := NewKeyHandlers(ks, "admin-secret")
	h.SetCreditStore(store)
	getKey := func() *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodGet, "/-/keys/"+keyID+"?key_id="+keyID, nil)
		req.Header.Set("Authorization", "Bearer admin-secret")
		w := httptest.NewRecorder()
		h.GetKey(w, req)
		return w
	}

	localBefore := keys[0].BalanceMicros()
	sharedBefore := store.balances[keyID]
	w := getKey()
	if w.Code != http.StatusOK {
		t.Fatalf("shared balance status = %d, body = %s", w.Code, w.Body.String())
	}
	var resp map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("decode shared balance response: %v", err)
	}
	if got, ok := resp["credit_balance"].(float64); !ok || got != 0.40 {
		t.Fatalf("credit_balance = %v, want 0.40", resp["credit_balance"])
	}
	if got := keys[0].BalanceMicros(); got != localBefore {
		t.Fatalf("local balance changed: got %d, want %d", got, localBefore)
	}
	if got := store.balances[keyID]; got != sharedBefore {
		t.Fatalf("shared balance changed: got %d, want %d", got, sharedBefore)
	}

	for _, tc := range []struct {
		name        string
		unavailable bool
		remove      bool
	}{
		{name: "store unavailable", unavailable: true},
		{name: "balance absent", remove: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			store.unavailable = tc.unavailable
			if tc.remove {
				delete(store.balances, keyID)
			}
			w := getKey()
			if w.Code != http.StatusOK {
				t.Fatalf("status = %d, body = %s", w.Code, w.Body.String())
			}
			var body map[string]any
			if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
				t.Fatalf("decode response: %v", err)
			}
			if _, ok := body["credit_balance"]; ok {
				t.Fatalf("response contains credit_balance: %s", w.Body.String())
			}
			if got := keys[0].BalanceMicros(); got != localBefore {
				t.Fatalf("local balance changed: got %d, want %d", got, localBefore)
			}
		})
		store.unavailable = false
		if tc.remove {
			store.balances[keyID] = sharedBefore
		}
	}
}
