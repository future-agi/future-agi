package credits

// OME-1159: a managed key's prepaid balance must never read higher than
// what was charged. On Standalone the gateway's Redis never evicts: at its
// memory cap the deduct after a response is refused (OOM) while the balance
// still reads. The charge then lands only locally, and a check that took the
// stale Redis balance (and copied it over the local one) would let the key
// keep spending past its balance for as long as the store is full.

import (
	"context"
	"testing"
)

// fullRedisCredit refuses deducts while full; reads answer what it holds.
type fullRedisCredit struct {
	balance int64
	full    bool
}

func (f *fullRedisCredit) DeductMicros(_ string, amount int64) (int64, bool) {
	if f.full {
		return 0, false
	}
	f.balance -= amount
	return f.balance, true
}
func (f *fullRedisCredit) ForceDeductMicros(id string, amount int64) (int64, bool) {
	return f.DeductMicros(id, amount)
}
func (f *fullRedisCredit) GetBalance(string) (int64, bool) { return f.balance, true }
func (f *fullRedisCredit) Available() bool                 { return true }

func TestOME1159AFullCreditStoreNeverAdmitsPastTheBalance(t *testing.T) {
	ks := newKeyStore()
	managed := findKey(ks, "managed")
	p := New(true, ks)
	store := &fullRedisCredit{balance: 1_000_000, full: true} // $1, and the store is full
	p.SetRedisCredit(store)

	charge := func() {
		rc := makeRC(managed.ID, "managed")
		defer rc.Release()
		rc.Metadata["cost"] = "0.6"
		p.ProcessResponse(context.Background(), rc)
	}
	check := func() string {
		rc := makeRC(managed.ID, "managed")
		defer rc.Release()
		if res := p.checkKeyBalance(context.Background(), rc); res.Error != nil {
			return res.Error.Code
		}
		return "allowed"
	}
	if got := check(); got != "allowed" {
		t.Fatalf("$1 balance: %s, want allowed", got)
	}
	charge()
	charge() // $1.20 charged while Redis refused both deducts
	if got := check(); got == "allowed" {
		t.Fatalf("$1.20 charged on a $1 balance while the store refused writes: allowed (the check read the stale Redis balance)")
	}

	// Once the store takes writes again the unrecorded charges reach it.
	store.full = false
	_ = check()
	if store.balance != 1_000_000-1_200_000 {
		t.Fatalf("Redis balance %d after the store recovered, want %d", store.balance, 1_000_000-1_200_000)
	}
}
