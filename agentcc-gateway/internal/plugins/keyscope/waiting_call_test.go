package keyscope

import (
	"context"
	"testing"
	"time"

	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A call that waits for its cost is counted when it is settled, with that amount.
func TestWaitingCallIsBookedWithItsFinalCost(t *testing.T) {
	store, keys := newStore(t, "1.00", "monthly")
	spend := ks.NewSpend(nil)
	p := New(store, spend)
	key := keys[rawBudgeted]
	b, _ := ks.ParseBudget(store.MetadataOf(key))
	spent := func() int64 { return spend.Spent("org-1", key.ID, b, time.Now()) }

	rc := rcFor(key)
	defer rc.Release()
	rc.Metadata["cost"] = "0.60"
	booking, err := p.Booking(rc)
	if err != nil || booking == nil {
		t.Fatalf("booking %s, %v", booking, err)
	}
	rc.Billing.WaitsForCost = true
	p.ProcessResponse(context.Background(), rc)
	if err := p.Keep(context.Background(), booking, time.Hour); err != nil || spent() != 0 {
		t.Fatalf("spent %d before the cost is known, %v; want 0", spent(), err)
	}
	if err := p.Book(context.Background(), booking, 250_000); err != nil || spent() != 250_000 {
		t.Fatalf("spent %d, %v; want 250000", spent(), err)
	}
}

func TestOnlyABudgetedKeyHasABooking(t *testing.T) {
	store, keys := newStore(t, "1.00", "monthly")
	p := New(store, ks.NewSpend(nil))
	for name, rc := range map[string]*models.RequestContext{
		"no budget": rcFor(keys[rawPlain]),
		"no key":    models.AcquireRequestContext(),
	} {
		if booking, err := p.Booking(rc); booking != nil || err != nil {
			t.Errorf("%s: booking %s, %v; want none", name, booking, err)
		}
		rc.Release()
	}
	if err := p.Book(context.Background(), []byte(`{"key_id":"deleted"}`), 5); err != nil {
		t.Errorf("a key that is gone: %v", err)
	}
	if err := p.Book(context.Background(), []byte(`{`), 5); err == nil {
		t.Error("a damaged booking is counted")
	}
}
