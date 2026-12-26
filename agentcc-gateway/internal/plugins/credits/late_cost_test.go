package credits

import (
	"context"
	"encoding/json"
	"errors"
	"maps"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// noteBooker books what note says.
type noteBooker struct {
	name, note string
	err        error
}

func (b noteBooker) Name() string { return b.name }
func (b noteBooker) Booking(*models.RequestContext) (json.RawMessage, error) {
	if b.note == "" {
		return nil, b.err
	}
	return json.RawMessage(b.note), b.err
}
func (noteBooker) Keep(context.Context, json.RawMessage, time.Duration) error       { return nil }
func (noteBooker) Book(context.Context, string, bool, json.RawMessage, int64) error { return nil }

func TestOnlyTheLastSentAttemptWaits(t *testing.T) {
	for name, tc := range map[string]struct {
		change func(*models.RequestContext, *models.Attempt)
		want   bool
	}{
		"a stopped stream":        {func(*models.RequestContext, *models.Attempt) {}, true},
		"a time limit ended it":   {func(_ *models.RequestContext, a *models.Attempt) { a.CallerStopped = false }, true},
		"it ended with its usage": {func(_ *models.RequestContext, a *models.Attempt) { a.UnfinishedStream = false }, false},
		"no generation id":        {func(_ *models.RequestContext, a *models.Attempt) { a.StreamCostLookup.GenerationID = "" }, false},
		"a free model":            {func(_ *models.RequestContext, a *models.Attempt) { a.Pricing.HoldMicros = 0 }, false},
		"an own key":              {func(_ *models.RequestContext, a *models.Attempt) { a.CredentialType = models.CredentialBYOK }, false},
		"no hold":                 {func(rc *models.RequestContext, _ *models.Attempt) { rc.Billing.Reserved = false }, false},
		"an owned request":        {func(rc *models.RequestContext, _ *models.Attempt) { rc.Billing.OwnedRequest = true }, false},
	} {
		t.Run(name, func(t *testing.T) {
			g := newManagedGateway(t, 1_000_000)
			rc := stoppedRequest(t, g, "req", 100, 1000, 700, 300)
			defer rc.Release()
			rc.UpdateAttempt(rc.AttemptsSnapshot()[0].AttemptID, func(a *models.Attempt) { tc.change(rc, a) })
			rc.AddAttempt(models.Attempt{Outcome: models.OutcomeSkipped, CredentialType: models.CredentialManaged})
			_, _, got := lateCostAttempt(rc)
			if got != tc.want {
				t.Errorf("waits = %t, want %t", got, tc.want)
			}
			if rc.AddAttempt(models.Attempt{Outcome: models.OutcomeSuccess, CredentialType: models.CredentialManaged}); got {
				if _, _, ok := lateCostAttempt(rc); ok {
					t.Error("a request that another attempt answered waits")
				}
			}
		})
	}
}

// The record has the fallback, and at the final cost only the attempt that was asked
// for changes.
func TestWaitingRecordAndItsFinalCost(t *testing.T) {
	g := newManagedGateway(t, 1_000_000)
	g.plugin.SetLateCosts(LateCosts{Bookers: []finalcost.Booker{noteBooker{name: "one", note: `{"a":1}`}, noteBooker{name: "none"}}})
	rc := stoppedRequest(t, g, "req", 0, 1000, 700, 315)
	defer rc.Release()
	first := rc.AttemptsSnapshot()[0]
	rc.UpdateAttempt(first.AttemptID, func(a *models.Attempt) { a.ProcessingFeeBps, a.UpstreamFeeBps = 320, 550 })
	before, metadata := rc.Billing, maps.Clone(rc.Metadata)
	a, lookup, ok := lateCostAttempt(rc)
	if !ok {
		t.Fatal("the call does not wait")
	}
	ended := time.Unix(1_700_000_000, 0)
	rec, err := g.plugin.waitingRecord(rc, testOrg, a, lookup, ended)
	if err != nil {
		t.Fatal(err)
	}
	if rec.OrgID != testOrg || rec.HoldID != "req" || rec.AttemptID != first.AttemptID || rec.GenerationID != "gen-1" ||
		rec.Credential != "key-1" || !rec.EndedAt.Equal(ended) || rec.Fallback.BilledMicros != 315 || rec.Fallback.UpstreamMicros != 300 || !rec.Fallback.UsageEstimated {
		t.Fatalf("record %+v", rec)
	}
	// The call may still not wait.
	if after := rc.Billing; after.BilledMicros != 0 || after.UpstreamMicros != 0 || after.LandedMicros != 0 || after.MarkupMicros != 0 ||
		after.CostSource != before.CostSource || after.UsageEstimated || !maps.Equal(rc.Metadata, metadata) {
		t.Errorf("the request changed to %+v, %v", after, rc.Metadata)
	}
	if after := rc.AttemptsSnapshot()[0]; after.BilledCostMicros != 0 || after.UpstreamCostMicros != 0 || after.LandedCostMicros != 0 || after.CostSource != a.CostSource {
		t.Errorf("the attempt changed to %+v", after)
	}
	if len(rec.Bookings) != 1 || string(rec.Bookings["one"]) != `{"a":1}` {
		t.Errorf("bookings %s", rec.Bookings)
	}
	if raw, _ := json.Marshal(rec); strings.Contains(string(raw), "Bearer") || strings.Contains(string(raw), `"content"`) {
		t.Errorf("the record has a key or a text: %s", raw)
	}

	for _, tc := range []struct{ upstream, billed, landed int64 }{
		{200, 210, 211 + 7}, // below the fallback: 200 plus 5.5%, and 3.2% of 210, each to the nearest micro
		{10_000, 10_500, 10_550 + 336},
	} {
		s := atFinalCost(rec, tc.upstream)
		if s.BilledMicros != tc.billed || s.UpstreamMicros != tc.upstream || s.MarkupMicros != tc.billed-tc.upstream || s.LandedMicros != tc.landed ||
			s.CostSource != "provider_reported" || s.UsageEstimated || s.Attempts[0].BilledMicros != tc.billed || s.Attempts[0].UpstreamMicros != tc.upstream {
			t.Errorf("at %d upstream: %+v", tc.upstream, s)
		}
	}
	if rec.Fallback.BilledMicros != 315 || rec.Fallback.Attempts[0].BilledMicros != 315 {
		t.Error("the fallback of the record was changed")
	}
}

func TestFinalCostKeepsTheOtherAttempts(t *testing.T) {
	g := newManagedGateway(t, 1_000_000)
	rc := managedRequest("req", 1000)
	defer rc.Release()
	rc.AddAttempt(models.Attempt{CredentialType: models.CredentialManaged, Billable: true, BilledCostMicros: 70, UpstreamCostMicros: 60, LandedCostMicros: 65})
	rc.AddAttempt(models.Attempt{CredentialType: models.CredentialManaged, Billable: true, BilledCostMicros: 315, UpstreamCostMicros: 300, LandedCostMicros: 300})
	rc.Billing.BilledMicros, rc.Billing.UpstreamMicros, rc.Billing.LandedMicros, rc.Billing.MarkupBps = 385, 360, 365, 500
	rc.Billing.UsageEstimated = true
	g.plugin.SetLateCosts(LateCosts{})
	rec, err := g.plugin.waitingRecord(rc, testOrg, rc.AttemptsSnapshot()[1], models.CostLookup{}, time.Now())
	if err != nil {
		t.Fatal(err)
	}
	s := atFinalCost(rec, 1000)
	if s.BilledMicros != 1050+70 || s.UpstreamMicros != 1000+60 || s.LandedMicros != 1000+65 || !s.UsageEstimated || s.Attempts[0].BilledMicros != 70 {
		t.Errorf("settlement %+v", s)
	}
}

func TestWaitingRecordNeedsEveryBooking(t *testing.T) {
	g := newManagedGateway(t, 1_000_000)
	broken := errors.New("broken")
	g.plugin.SetLateCosts(LateCosts{Bookers: []finalcost.Booker{noteBooker{name: "budget", err: broken}}})
	rc := managedRequest("req", 1000)
	defer rc.Release()
	if _, err := g.plugin.waitingRecord(rc, testOrg, models.Attempt{}, models.CostLookup{}, time.Now()); !errors.Is(err, broken) {
		t.Errorf("error %v, want that of the booker", err)
	}
}
