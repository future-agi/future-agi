package redisstate

import (
	"errors"
	"testing"
	"time"
)

func TestCreditStore_LookupBalance_Unavailable(t *testing.T) {
	nilStore := NewCreditStore(nil, "test:lookup:nil:")
	if bal, exists, err := nilStore.LookupBalance("key1"); !errors.Is(err, ErrCreditStoreUnavailable) || exists || bal != -1 {
		t.Fatalf("nil client LookupBalance = (%d, %v, %v), want (-1, false, ErrCreditStoreUnavailable)", bal, exists, err)
	}
	if bal, err := nilStore.GetBalanceStrict("key1"); !errors.Is(err, ErrCreditStoreUnavailable) || bal != -1 {
		t.Fatalf("nil client GetBalanceStrict = (%d, %v), want (-1, ErrCreditStoreUnavailable)", bal, err)
	}

	openClient := openBreakerClient(t)
	openStore := NewCreditStore(openClient, "test:lookup:open:")
	if bal, exists, err := openStore.LookupBalance("key1"); !errors.Is(err, ErrCreditStoreUnavailable) || exists || bal != -1 {
		t.Fatalf("open breaker LookupBalance = (%d, %v, %v), want (-1, false, ErrCreditStoreUnavailable)", bal, exists, err)
	}
}

func TestCreditStore_Redis_LookupBalance_AbsentVsExplicitZero(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()

	ts := time.Now().Format("150405.000000")
	cs := NewCreditStore(client, "test:lookup:absentzero:"+ts+":")

	absentKey := "absent-" + ts
	bal, exists, err := cs.LookupBalance(absentKey)
	if err != nil {
		t.Fatalf("LookupBalance(absent) unexpected err = %v", err)
	}
	if exists || bal != 0 {
		t.Fatalf("LookupBalance(absent) = (%d, %v), want (0, false)", bal, exists)
	}
	if strictBal, strictErr := cs.GetBalanceStrict(absentKey); !errors.Is(strictErr, ErrBalanceAbsent) || strictBal != -1 {
		t.Fatalf("GetBalanceStrict(absent) = (%d, %v), want (-1, ErrBalanceAbsent)", strictBal, strictErr)
	}

	// Explicitly store 0: must be reported as existing with balance 0.
	zeroKey := "zero-" + ts
	if !cs.SetBalance(zeroKey, 0) {
		t.Fatal("SetBalance(zero, 0) failed")
	}
	bal, exists, err = cs.LookupBalance(zeroKey)
	if err != nil {
		t.Fatalf("LookupBalance(zero) unexpected err = %v", err)
	}
	if !exists || bal != 0 {
		t.Fatalf("LookupBalance(zero) = (%d, %v), want (0, true)", bal, exists)
	}
	if strictBal, strictErr := cs.GetBalanceStrict(zeroKey); strictErr != nil || strictBal != 0 {
		t.Fatalf("GetBalanceStrict(zero) = (%d, %v), want (0, nil)", strictBal, strictErr)
	}

	// Positive balance also returns exists=true with exact value.
	posKey := "pos-" + ts
	if !cs.SetBalance(posKey, 420_000) {
		t.Fatal("SetBalance(pos, 420000) failed")
	}
	bal, exists, err = cs.LookupBalance(posKey)
	if err != nil || !exists || bal != 420_000 {
		t.Fatalf("LookupBalance(pos) = (%d, %v, %v), want (420000, true, nil)", bal, exists, err)
	}
}

func TestCreditStore_Redis_LookupBalance_ReclaimsExpiredHoldBeforeReporting(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()

	now := time.Now().UTC()
	ts := now.Format("150405.000000")
	cs := NewCreditStore(client, "test:lookup:sweep:"+ts+":")
	cs.now = func() time.Time { return now }

	keyID := "sweep-" + ts
	if !cs.SetBalance(keyID, 100_000) {
		t.Fatal("SetBalance failed")
	}
	if rem, ok := cs.ReserveKeyHold(keyID, "h1", 100_000, 10*time.Second); !ok || rem != 0 {
		t.Fatalf("ReserveKeyHold = (%d, %v), want (0, true)", rem, ok)
	}

	// While hold is active, key explicitly exists at 0.
	if bal, exists, err := cs.LookupBalance(keyID); err != nil || !exists || bal != 0 {
		t.Fatalf("while held LookupBalance = (%d, %v, %v), want (0, true, nil)", bal, exists, err)
	}

	// After hold expires, LookupBalance reclaims it and reports exists=true, bal=100_000.
	now = now.Add(15 * time.Second)
	if bal, exists, err := cs.LookupBalance(keyID); err != nil || !exists || bal != 100_000 {
		t.Fatalf("after expiry LookupBalance = (%d, %v, %v), want (100000, true, nil)", bal, exists, err)
	}
}
