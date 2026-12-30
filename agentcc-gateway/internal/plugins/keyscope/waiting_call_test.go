package keyscope

import (
	"context"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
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
	if err := p.Book(context.Background(), "late", false, booking, 250_000); err != nil || spent() != 250_000 {
		t.Fatalf("spent %d, %v; want 250000", spent(), err)
	}
}

// A gateway that has just started settles waiting calls before it knows their keys. The
// key's budget counts them all the same. A key that it knows counts on its budget of now.
func TestWaitingCallCountsBeforeItsKeyIsKnown(t *testing.T) {
	for _, period := range []string{ks.PeriodDaily, ks.PeriodWeekly, ks.PeriodMonthly, ks.PeriodGrant} {
		t.Run(period, func(t *testing.T) {
			store, keys := newStore(t, "1.00", period)
			key, spend := keys[rawBudgeted], ks.NewSpend(nil)
			rc := rcFor(key)
			defer rc.Release()
			booking, err := New(store, spend).Booking(rc)
			if err != nil {
				t.Fatal(err)
			}
			started := New(auth.NewKeyStore(config.AuthConfig{Enabled: true}), spend)
			if err := started.Book(context.Background(), "late", false, booking, 250_000); err != nil {
				t.Fatal(err)
			}
			b, _ := ks.ParseBudget(store.MetadataOf(key))
			if got := spend.Spent("org-1", key.ID, b, time.Now()); got != 250_000 {
				t.Errorf("spent %d before the key is known, want 250000", got)
			}

			other := map[string]string{ks.PeriodDaily: ks.PeriodMonthly, ks.PeriodWeekly: ks.PeriodGrant, ks.PeriodMonthly: ks.PeriodDaily, ks.PeriodGrant: ks.PeriodWeekly}[period]
			changed, _ := newStore(t, "1.00", other)
			spend = ks.NewSpend(nil)
			if err := New(changed, spend).Book(context.Background(), "late", false, booking, 250_000); err != nil {
				t.Fatal(err)
			}
			b, _ = ks.ParseBudget(changed.MetadataOf(changed.Lookup(rawBudgeted)))
			if got := spend.Spent("org-1", key.ID, b, time.Now()); got != 250_000 {
				t.Errorf("spent %d on the budget of now, want 250000", got)
			}
		})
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
	if err := p.Book(context.Background(), "late", false, []byte(`{"key_id":"deleted"}`), 5); err != nil {
		t.Errorf("a key that is gone: %v", err)
	}
	if err := p.Book(context.Background(), "late", false, []byte(`{`), 5); err == nil {
		t.Error("a damaged booking is counted")
	}
}
