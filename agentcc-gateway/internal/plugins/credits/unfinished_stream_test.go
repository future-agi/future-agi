package credits

import (
	"context"
	"strconv"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A stream that its caller stopped and whose cost could be asked for is charged the
// larger of the price of its text and Pricing.StoppedMicros, and never more than its
// hold. Any other one keeps its price.
func TestStoppedStreamCharge(t *testing.T) {
	const hold, unanswered, stopped = 1000, 700, 300
	for name, tc := range map[string]struct {
		text, hold int64
		change     func(*models.Attempt)
		want       int64
		source     models.CostSource
	}{
		"no text":               {0, hold, nil, stopped, models.CostSourceCatalogMax},
		"a short text":          {299, hold, nil, stopped, models.CostSourceCatalogMax},
		"an equal text":         {stopped, hold, nil, stopped, models.CostSourceCatalog},
		"a long text":           {301, hold, nil, 301, models.CostSourceCatalog},
		"a text above the hold": {1001, hold, nil, hold, models.CostSourceCatalogMax},
		"a free model":          {0, 0, nil, 0, ""},
		"no generation id":      {299, hold, func(a *models.Attempt) { a.StreamCostLookup = models.CostLookup{} }, 299, models.CostSourceCatalog},
		"no id and no text":     {0, hold, func(a *models.Attempt) { a.StreamCostLookup = models.CostLookup{} }, 0, ""},
		"a fee and no text":     {0, hold, func(a *models.Attempt) { a.Pricing.FeeMicros = 50 }, stopped + 50, models.CostSourceCatalogMax},
		"a fee and a long text": {301, hold, func(a *models.Attempt) { a.Pricing.FeeMicros = 50 }, 351, models.CostSourceCatalogMax},
		"a fee above the hold":  {0, hold, func(a *models.Attempt) { a.Pricing.FeeMicros = 5000 }, hold, models.CostSourceCatalogMax},
		"a fee and no id":       {299, hold, func(a *models.Attempt) { a.Pricing.FeeMicros, a.StreamCostLookup = 50, models.CostLookup{} }, 299, models.CostSourceCatalog},
		"two ids":               {299, hold, func(a *models.Attempt) { a.Generation.ID = "gen-2" }, 299, models.CostSourceCatalog},
		"not by its caller":     {299, hold, func(a *models.Attempt) { a.CallerStopped = false }, 299, models.CostSourceCatalog},
		"a time limit ended it": {299, hold, func(a *models.Attempt) { a.CallerStopped, a.DispatchedWithoutUsage = false, true }, unanswered, models.CostSourceCatalogMax},
	} {
		t.Run(name, func(t *testing.T) {
			g := newManagedGateway(t, 1_000_000)
			rc := stoppedRequest(t, g, name, tc.text, tc.hold, unanswered, stopped)
			defer rc.Release()
			if tc.change != nil {
				rc.UpdateAttempt(rc.AttemptsSnapshot()[0].AttemptID, tc.change)
			}
			g.plugin.ProcessResponse(context.Background(), rc)

			acct, recs := g.account(t), g.records(t)
			if acct.SpentMicros != tc.want || acct.HeldMicros != 0 || rc.Billing.BilledMicros != tc.want {
				t.Fatalf("spent %d, held %d, billed %d; want %d and nothing held", acct.SpentMicros, acct.HeldMicros, rc.Billing.BilledMicros, tc.want)
			}
			if len(recs) != 1 || (recs[0]["kind"] == "void") != (tc.want == 0) {
				t.Fatalf("records = %v, want one, a void only for a charge of 0", recs)
			}
			if got := rc.AttemptsSnapshot()[0].CostSource; tc.want > 0 && got != tc.source {
				t.Errorf("cost source %q, want %q", got, tc.source)
			}
		})
	}
}

// The other attempts of the request keep their price.
func TestStoppedStreamLeavesTheOtherAttempts(t *testing.T) {
	g := newManagedGateway(t, 1_000_000)
	rc := stoppedRequest(t, g, "req-two", 0, 1000, 700, 300)
	defer rc.Release()
	rc.AddAttempt(models.Attempt{
		Kind: models.AttemptModelFallback, Provider: rc.Provider, Model: rc.Request.Model, CredentialType: models.CredentialManaged,
		Outcome: models.OutcomeSuccess, Billable: true, BilledCostMicros: 70, UpstreamCostMicros: 67, CostSource: models.CostSourceCatalog,
		Pricing: &models.AttemptPricing{HoldMicros: 500},
	})
	rc.Billing.BilledMicros += 70
	g.plugin.ProcessResponse(context.Background(), rc)
	if acct := g.account(t); acct.SpentMicros != 370 {
		t.Fatalf("spent %d, want 300 for the stopped stream and 70 for the other attempt", acct.SpentMicros)
	}
}

// StoppedMicros is the estimate for the call's own output limit, at most
// managed.reserve_default_output_tokens.
func TestStoppedMicrosBoundsTheOutput(t *testing.T) {
	most := DefaultSettings().ReserveDefaultOutputTokens
	estimate := func(limit int, stream bool) (stopped, unanswered int64) {
		g := newManagedGateway(t, 1_000_000_000)
		rc := managedRequest("req-"+strconv.Itoa(limit), limit)
		defer rc.Release()
		if rc.IsStream = stream; limit == 0 {
			rc.Request.MaxTokens = nil
		}
		if res := g.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
			t.Fatal(res.Error)
		}
		p := models.NewAttemptPricing(&rc.Billing)
		if p.StoppedMicros != nil {
			stopped = p.StoppedMicros(rc)
		}
		return stopped, p.WithoutUsage()
	}
	_, atMost := estimate(most, true)
	for _, tc := range []struct {
		limit int
		less  bool // than the charge without an answer
	}{{1000, false}, {most, false}, {most + 1, true}, {32_000, true}, {0, false}} {
		stopped, unanswered := estimate(tc.limit, true)
		if want := min(unanswered, atMost); stopped <= 0 || stopped != want || (stopped < unanswered) != tc.less {
			t.Errorf("limit %d: %d, want %d; without an answer %d", tc.limit, stopped, want, unanswered)
		}
	}
	if stopped, _ := estimate(1000, false); stopped != 0 {
		t.Errorf("a call that does not stream has %d, want 0", stopped)
	}
}

// stoppedRequest is a held request whose one attempt is a stream that its caller
// stopped, whose cost can be asked for, and that the cost plugin priced at text.
func stoppedRequest(t *testing.T, g *managedGateway, id string, text, hold, unanswered, stopped int64) *models.RequestContext {
	t.Helper()
	rc := heldManagedRequest(t, g, id, models.OutcomeCancelled, models.ErrClassCancelled)
	rc.UpdateAttempt(rc.AttemptsSnapshot()[0].AttemptID, func(a *models.Attempt) {
		a.UnfinishedStream, a.CallerStopped = true, true
		a.StreamCostLookup = models.CostLookup{GenerationID: "gen-1", Credential: "key-1"}
		a.Pricing = &models.AttemptPricing{HoldMicros: hold, UnansweredMicros: &unanswered, StoppedMicros: func(*models.RequestContext) int64 { return stopped }}
		a.Billable, a.BilledCostMicros, a.CostSource = text > 0, text, models.CostSourceCatalog
	})
	rc.Billing.BilledMicros, rc.Billing.AttemptHoldMicros = text, hold
	return rc
}
