package server

import (
	"context"
	"math"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A pooled answer with no reported cost is priced from the model table at the
// request's start, as the cost plugin prices it, not at the clock. 1M input
// and 100k output tokens of Gemini 3.7 Flash cost $1.125 at the 2026 rates and
// $2.25 at the 2027 rates.
func TestAccountPoolUsageWithoutACostIsPricedAtTheRequestStart(t *testing.T) {
	lastOf2026 := time.Date(2026, 12, 31, 23, 59, 59, 0, time.UTC)
	firstOf2027 := time.Date(2027, 1, 1, 0, 0, 0, 0, time.UTC)
	for _, tc := range []struct {
		name         string
		start, clock time.Time
		want         float64
	}{
		{"recorded after midnight", lastOf2026, firstOf2027, 1.125},
		{"started in 2027", firstOf2027, lastOf2026, 2.25},
	} {
		t.Run(tc.name, func(t *testing.T) {
			restore := modeldb.SetPricingClock(func() time.Time { return tc.clock })
			defer restore()
			h, mgr, caller := newReauthAttributionHarness(t)
			var db atomic.Pointer[modeldb.ModelDB]
			db.Store(modeldb.New(modeldb.BundledModels, nil))
			h.modelDB = &db
			rc := reauthAttrRC()
			rc.Model = "gemini/gemini-3.7-flash"
			rc.StartTime = tc.start
			noteAccountPoolAttempt(rc, reauthAttrPoolInstance())
			rc.ServedBy = reauthAttrPoolInstance()
			rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{
				PromptTokens: 1_000_000, CompletionTokens: 100_000, TotalTokens: 1_100_000,
			}}
			h.recordAccountPoolOutcome(context.Background(), rc, nil)
			view, err := mgr.GetAccount(caller, reauthAttrAccount)
			if err != nil {
				t.Fatalf("GetAccount: %v", err)
			}
			if got := view.Quota.MonthlyUSDUsed; math.Abs(got-tc.want) > 1e-4 {
				t.Fatalf("monthly_usd_used = %v, want %v", got, tc.want)
			}
		})
	}
}
