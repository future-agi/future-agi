package agentbudget

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// stoppedCall is a call in run "r" that ran on an own key first, for 40 micros, and then
// on credits, where it is charged 900 when no cost comes. It has a second hold.
func stoppedCall(t *testing.T, p *Plugin) *models.RequestContext {
	t.Helper()
	rc := inRun(call(t, 100), "r", 1)
	rc.Metadata["billing_mode"] = models.BillingModeManaged
	if err := admit(p, rc, nil); err != nil {
		t.Fatal(err)
	}
	st, _ := p.states.Load(rc)
	more := st.(*runState).holdID + ":2"
	if _, refusal, err := p.scopes.Reserve(bg, testOrg, "r", more, 500, ScopeOptions{LimitMicros: -1}); err != nil || refusal != nil {
		t.Fatal(refusal, err)
	}
	st.(*runState).moreHolds = []string{more}
	for _, a := range []models.Attempt{
		{Provider: "own", CredentialType: models.CredentialBYOK, Outcome: models.OutcomeError, Billable: true, UpstreamCostMicros: 40},
		{Provider: "p", CredentialType: models.CredentialManaged, Outcome: models.OutcomeError, Billable: true, UpstreamCostMicros: 850, BilledCostMicros: 900},
	} {
		rc.UpdateAttempt(rc.AddAttempt(a).AttemptID, func(x *models.Attempt) {
			x.Billable, x.UpstreamCostMicros, x.BilledCostMicros = a.Billable, a.UpstreamCostMicros, a.BilledCostMicros
		})
	}
	return rc
}

func TestRunCountsAWaitingCallOnce(t *testing.T) {
	for name, tc := range map[string]struct {
		micros, want int64
		stopped      bool
		forgotten    bool
	}{
		"its cost":           {micros: 300, want: 340},
		"no charge":          {micros: 0, want: 40},
		"the run is stopped": {micros: 300, want: 340, stopped: true},
		"the run is gone":    {micros: 300, want: 340, forgotten: true},
	} {
		t.Run(name, func(t *testing.T) {
			store, rdb, prefix := testStore(t)
			p := testPlugin(store, cardTokens, nil)
			rc := stoppedCall(t, p)
			held := peek(t, store, "r").HeldMicros
			booking, err := p.Booking(rc)
			if err != nil || held <= 500 {
				t.Fatalf("booking %v, held %d", err, held)
			}
			rc.Billing.WaitsForCost = true
			p.ProcessResponse(bg, rc)
			rc.RunFinalizers()
			if s := peek(t, store, "r"); s.SpentMicros != 0 || s.HeldMicros != held {
				t.Fatalf("while it waits: spent %d, held %d; want 0, %d", s.SpentMicros, s.HeldMicros, held)
			}
			another := testPlugin(store, cardTokens, nil) // on another gateway
			if err := another.Keep(bg, booking, time.Hour); err != nil {
				t.Fatal(err)
			}
			for _, h := range rdb.ZRangeWithScores(bg, prefix+"abud:{"+testOrg+"}:r:holdexp", 0, -1).Val() {
				if left := time.Until(time.UnixMilli(int64(h.Score))); left < 59*time.Minute {
					t.Errorf("%v lives for %v, want an hour", h.Member, left)
				}
			}
			if tc.stopped {
				if err := store.Stop(bg, testOrg, "r", "by a person", time.Hour); err != nil {
					t.Fatal(err)
				}
			}
			if tc.forgotten {
				rdb.Del(bg, scanKeys(rdb, prefix)...)
				if err := another.Keep(bg, booking, time.Hour); err == nil {
					t.Error("Keep does not say that the holds are gone")
				}
			}
			if err := another.Book(bg, "late", false, booking, tc.micros); err != nil {
				t.Fatal(err)
			}
			if s := peek(t, store, "r"); s.SpentMicros != tc.want || s.HeldMicros != 0 || s.Stopped != tc.stopped {
				t.Errorf("spent %d, held %d, stopped %v; want %d, 0, %v", s.SpentMicros, s.HeldMicros, s.Stopped, tc.want, tc.stopped)
			}
			if err := admit(another, inRun(call(t, 100), "r", 1), nil); (err != nil) != tc.stopped {
				t.Errorf("a new call of the run: %v, want it refused: %v", err, tc.stopped)
			}
		})
	}
}

func TestOnlyACallThatHoldsInARunHasABooking(t *testing.T) {
	store, _, _ := testStore(t)
	p := testPlugin(store, cardTokens, nil)
	capped := call(t, 100) // it has a limit of its own, and no run
	limit := 1.0
	capped.Agent.MaxCostUSD = &limit
	for name, rc := range map[string]*models.RequestContext{"no run": call(t, 100), "a limit without a run": capped} {
		if err := admit(p, rc, nil); err != nil {
			t.Fatal(err)
		}
		if booking, err := p.Booking(rc); booking != nil || err != nil {
			t.Errorf("%s: booking %s, %v; want none", name, booking, err)
		}
	}
	if p.Keep(bg, []byte("{"), time.Hour) == nil || p.Book(bg, "late", false, []byte("{"), 5) == nil {
		t.Error("no error for a booking that cannot be read")
	}
	down := testPlugin(redisstate.NewAgentBudgetStore(nil, ""), cardTokens, nil)
	booking := []byte(`{"org":"o","scope":"r","hold":"h","more":["h2"]}`)
	if down.Keep(bg, booking, time.Hour) == nil || down.Book(bg, "late", false, booking, 5) == nil {
		t.Error("no error without Redis")
	}
}
