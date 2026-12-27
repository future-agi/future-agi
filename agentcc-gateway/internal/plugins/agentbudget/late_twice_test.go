package agentbudget

import "testing"

// A call that waited is settled again when its gateway stopped before it had ended the
// call, or another one took it over. Its run counts it once.
func TestALateCallBookedAgainCountsOnceOnItsRun(t *testing.T) {
	store, _, _ := testStore(t)
	p := testPlugin(store, cardTokens, nil)
	rc := stoppedCall(t, p)
	booking, err := p.Booking(rc)
	if err != nil {
		t.Fatal(err)
	}
	rc.Billing.WaitsForCost = true
	p.ProcessResponse(bg, rc)
	rc.RunFinalizers()
	another := testPlugin(store, cardTokens, nil)
	for i, by := range []*Plugin{another, p, another} { // p stood still
		if err := by.Book(bg, "late:req", i != 1, booking, 300); err != nil {
			t.Fatal(err)
		}
		if s := peek(t, store, "r"); s.SpentMicros != 340 || s.HeldMicros != 0 {
			t.Errorf("booked %d times: spent %d, held %d; want 340, 0", i+1, s.SpentMicros, s.HeldMicros)
		}
	}
	if err := p.Book(bg, "late:other", false, booking, 300); err != nil {
		t.Fatal(err)
	}
	if s := peek(t, store, "r"); s.SpentMicros != 680 {
		t.Errorf("with another call %d, want 680", s.SpentMicros)
	}
}
