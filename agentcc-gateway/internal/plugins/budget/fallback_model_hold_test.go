package budget

import (
	"context"
	"net/http"
	"testing"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestCheckHop_HoldsFallbackModelPerModelBudgetConcurrently(t *testing.T) {
	tr := budgetpkg.NewTracker(config.BudgetsConfig{
		Enabled: true,
		Keys: map[string]config.BudgetLevelConfig{
			"k1": {
				Limit:    100.0,
				Period:   "monthly",
				Hard:     boolPtr(true),
				PerModel: map[string]float64{"spare": 5.0},
			},
		},
	})
	p := New(tr, nil, true, nil)
	p.SetAdmissionEstimator(func(_ context.Context, _ *models.RequestContext, _ Attempt) CallEstimate {
		return CallEstimate{State: Estimated, USD: 3.0}
	})

	newRC := func() *models.RequestContext {
		return &models.RequestContext{
			Model:    "primary",
			Request:  &models.ChatCompletionRequest{Model: "primary"},
			Metadata: map[string]string{"auth_key_name": "k1"},
		}
	}

	// Two concurrent $3 calls both start on primary (allowed), then fail over to spare ($5 limit).
	rc1 := newRC()
	rc2 := newRC()
	if res := p.ProcessRequest(context.Background(), rc1); res.Error != nil {
		t.Fatalf("rc1 ProcessRequest refused: %+v", res.Error)
	}
	if res := p.ProcessRequest(context.Background(), rc2); res.Error != nil {
		t.Fatalf("rc2 ProcessRequest refused: %+v", res.Error)
	}

	// First fallback hop to spare ($3 <= $5) succeeds and holds $3 against spare.
	if err := p.CheckHop(context.Background(), rc1, "openai", "spare"); err != nil {
		t.Fatalf("rc1 CheckHop(spare) unexpected error: %+v", err)
	}

	// Second concurrent fallback hop to spare ($3 + $3 = $6 > $5) must be refused while rc1 is in flight.
	if err := p.CheckHop(context.Background(), rc2, "openai", "spare"); err == nil || err.Status != http.StatusTooManyRequests {
		t.Fatalf("rc2 CheckHop(spare) = %+v, want 429 refusal while rc1 holds $3 of $5", err)
	}

	// Releasing rc1's holds frees the $3 per-model hold on spare so rc2 can now proceed.
	p.releaseTrackerHolds(rc1)
	if err := p.CheckHop(context.Background(), rc2, "openai", "spare"); err != nil {
		t.Fatalf("rc2 CheckHop(spare) after rc1 release unexpected error: %+v", err)
	}
	p.releaseTrackerHolds(rc2)
}

func TestProcessRequest_ScheduledReplayHoldsFallbackModelBudget(t *testing.T) {
	tr := budgetpkg.NewTracker(config.BudgetsConfig{
		Enabled: true,
		Keys: map[string]config.BudgetLevelConfig{
			"k1": {
				Limit:    100.0,
				Period:   "monthly",
				Hard:     boolPtr(true),
				PerModel: map[string]float64{"spare": 5.0},
			},
		},
	})
	p := New(tr, nil, true, nil)
	p.SetAdmissionEstimator(func(_ context.Context, _ *models.RequestContext, _ Attempt) CallEstimate {
		return CallEstimate{State: Estimated, USD: 3.0}
	})

	newReplayRC := func() *models.RequestContext {
		return &models.RequestContext{
			Model:         "primary",
			FallbackModel: "spare",
			Request:       &models.ChatCompletionRequest{Model: "primary"},
			Metadata:      map[string]string{"auth_key_name": "k1"},
		}
	}

	rc1 := newReplayRC()
	rc2 := newReplayRC()
	if res := p.ProcessRequest(context.Background(), rc1); res.Error != nil {
		t.Fatalf("rc1 replay ProcessRequest refused: %+v", res.Error)
	}
	if res := p.ProcessRequest(context.Background(), rc2); res.Error == nil || res.Error.Status != http.StatusTooManyRequests {
		t.Fatalf("rc2 replay ProcessRequest = %+v, want 429 refusal on spare's $5 limit", res.Error)
	}
	p.releaseTrackerHolds(rc1)
}
