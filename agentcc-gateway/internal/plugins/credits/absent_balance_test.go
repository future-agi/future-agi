package credits

import (
	"context"
	"errors"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

type lookupAwareRedisCredit struct {
	available bool
	exists    bool
	balance   int64
	lookupErr error
}

func (f *lookupAwareRedisCredit) Available() bool { return f.available }
func (f *lookupAwareRedisCredit) GetBalance(string) (int64, bool) {
	if !f.available || f.lookupErr != nil {
		return -1, false
	}
	if !f.exists {
		return 0, true
	}
	return f.balance, true
}
func (f *lookupAwareRedisCredit) LookupBalance(string) (int64, bool, error) {
	if !f.available {
		return -1, false, errors.New("store unavailable")
	}
	if f.lookupErr != nil {
		return -1, false, f.lookupErr
	}
	if !f.exists {
		return 0, false, nil
	}
	return f.balance, true, nil
}
func (f *lookupAwareRedisCredit) DeductMicros(_ string, amt int64) (int64, bool) {
	f.balance -= amt
	return f.balance, true
}
func (f *lookupAwareRedisCredit) ForceDeductMicros(_ string, amt int64) (int64, bool) {
	f.balance -= amt
	return f.balance, true
}

type hasBalanceOnlyRedisCredit struct {
	available bool
	exists    bool
	hasOK     bool
	balance   int64
}

func (f *hasBalanceOnlyRedisCredit) Available() bool { return f.available }
func (f *hasBalanceOnlyRedisCredit) HasBalance(string) (bool, bool) {
	return f.exists, f.hasOK
}
func (f *hasBalanceOnlyRedisCredit) GetBalance(string) (int64, bool) {
	if !f.available {
		return -1, false
	}
	return f.balance, true
}
func (f *hasBalanceOnlyRedisCredit) DeductMicros(_ string, amt int64) (int64, bool) {
	f.balance -= amt
	return f.balance, true
}
func (f *hasBalanceOnlyRedisCredit) ForceDeductMicros(_ string, amt int64) (int64, bool) {
	f.balance -= amt
	return f.balance, true
}

func TestCheckKeyBalance_AbsentKeyFailsClosedAndDistinctFromExplicitZero(t *testing.T) {
	// 1. Missing Redis key -> 503 credit_state_unavailable, local balance preserved.
	ksAbsent := newKeyStore()
	managedAbsent := findKey(ksAbsent, "managed")
	initialLocal := managedAbsent.BalanceMicros()
	if initialLocal <= 0 {
		t.Fatalf("expected positive initial local balance, got %d", initialLocal)
	}

	pAbsent := New(true, ksAbsent)
	pAbsent.SetRedisCredit(&lookupAwareRedisCredit{
		available: true,
		exists:    false,
		balance:   0,
	})
	rcAbsent := makeRC(managedAbsent.ID, "managed")
	defer rcAbsent.Release()

	resAbsent := pAbsent.ProcessRequest(context.Background(), rcAbsent)
	if resAbsent.Error == nil {
		t.Fatal("expected missing Redis balance key to fail closed, got allowed")
	}
	if resAbsent.Error.Status != http.StatusServiceUnavailable {
		t.Fatalf("missing key status = %d, want 503", resAbsent.Error.Status)
	}
	if resAbsent.Error.Type != "credit_state_unavailable" {
		t.Fatalf("missing key error type = %q, want credit_state_unavailable", resAbsent.Error.Type)
	}
	if got := managedAbsent.BalanceMicros(); got != initialLocal {
		t.Fatalf("missing key clobbered local balance to %d, want preserved %d", got, initialLocal)
	}

	// 2. Explicit zero balance in Redis -> 402 insufficient_credits, local synced to 0.
	ksZero := newKeyStore()
	managedZero := findKey(ksZero, "managed")
	pZero := New(true, ksZero)
	pZero.SetRedisCredit(&lookupAwareRedisCredit{
		available: true,
		exists:    true,
		balance:   0,
	})
	rcZero := makeRC(managedZero.ID, "managed")
	defer rcZero.Release()

	resZero := pZero.ProcessRequest(context.Background(), rcZero)
	if resZero.Error == nil {
		t.Fatal("expected explicit zero Redis balance to be rejected, got allowed")
	}
	if resZero.Error.Status != http.StatusPaymentRequired {
		t.Fatalf("explicit zero status = %d, want 402", resZero.Error.Status)
	}
	if resZero.Error.Type != "insufficient_credits" {
		t.Fatalf("explicit zero error type = %q, want insufficient_credits", resZero.Error.Type)
	}
	if got := managedZero.BalanceMicros(); got != 0 {
		t.Fatalf("explicit zero local balance = %d, want 0", got)
	}

	// 3. Redis lookup error (transient outage) -> falls back to local balance.
	ksErr := newKeyStore()
	managedErr := findKey(ksErr, "managed")
	pErr := New(true, ksErr)
	pErr.SetRedisCredit(&lookupAwareRedisCredit{
		available: true,
		lookupErr: errors.New("redis timeout"),
	})
	rcErr := makeRC(managedErr.ID, "managed")
	defer rcErr.Release()

	resErr := pErr.ProcessRequest(context.Background(), rcErr)
	if resErr.Action != pipeline.Continue || resErr.Error != nil {
		t.Fatalf("expected transient Redis lookup error to fall back to local balance, got %+v", resErr.Error)
	}
}

func TestCheckKeyBalance_HasBalanceFallbackDistinguishesAbsentFromZero(t *testing.T) {
	ks := newKeyStore()
	managed := findKey(ks, "managed")
	initialLocal := managed.BalanceMicros()

	p := New(true, ks)
	store := &hasBalanceOnlyRedisCredit{available: true, exists: false, hasOK: true, balance: 0}
	p.SetRedisCredit(store)

	rc := makeRC(managed.ID, "managed")
	defer rc.Release()
	res := p.ProcessRequest(context.Background(), rc)
	if res.Error == nil || res.Error.Status != http.StatusServiceUnavailable {
		t.Fatalf("HasBalance=false status = %+v, want 503", res.Error)
	}
	if managed.BalanceMicros() != initialLocal {
		t.Fatalf("HasBalance=false clobbered local balance to %d, want %d", managed.BalanceMicros(), initialLocal)
	}

	// Now key exists at explicit 0 -> 402.
	store.exists = true
	rc2 := makeRC(managed.ID, "managed")
	defer rc2.Release()
	res2 := p.ProcessRequest(context.Background(), rc2)
	if res2.Error == nil || res2.Error.Status != http.StatusPaymentRequired {
		t.Fatalf("HasBalance=true, balance=0 status = %+v, want 402", res2.Error)
	}
}

func TestChargeKey_DeltaZeroDoesNotClobberLocalOnAbsentKey(t *testing.T) {
	ks := newKeyStore()
	managed := findKey(ks, "managed")
	managed.SetBalanceMicros(500_000)

	p := New(true, ks)
	p.SetRedisCredit(&lookupAwareRedisCredit{
		available: true,
		exists:    false,
		balance:   0,
	})

	rc := makeRC(managed.ID, "managed")
	defer rc.Release()
	// Simulate an in-Redis legacy hold equal to actual cost (delta == 0) whose
	// key disappeared before post-response reconciliation.
	rc.Billing.KeyHoldKeyID = managed.ID
	rc.Billing.KeyHoldMicros = 100_000
	rc.Billing.KeyHoldInRedis = true
	rc.Metadata["cost"] = "0.1"

	p.ProcessResponse(context.Background(), rc)
	if got := managed.BalanceMicros(); got != 500_000 {
		t.Fatalf("chargeKey delta==0 on absent key clobbered local balance to %d, want 500000", got)
	}
}
