package main

import (
	"context"
	"log/slog"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// loadSpendSummary performs a bounded-retry control-plane spend fetch.
// Production startup restoration runs through spendSeeder (main.go), which
// keeps blocking org budgets fail-closed (503 budget_state_unavailable) via
// budget.Plugin.RequireSpendSeed until the initial summary succeeds while
// keeping /readyz at 200 with a visible "budgets" hold status so non-budgeted
// traffic continues serving.
func loadSpendSummary(url, token, period string) *tenant.SpendSummary {
	backoff := 2 * time.Second
	const maxAttempts = 5
	for attempt := 1; ; attempt++ {
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		summary, err := tenant.SyncSpendFromControlPlane(ctx, url, token, period)
		cancel()
		if err == nil {
			return summary
		}
		if attempt == maxAttempts {
			slog.Error("spend seed exhausted retries", "period", period, "error", err)
			return nil
		}
		slog.Warn("spend seed failed, retrying", "attempt", attempt, "period", period, "backoff", backoff, "error", err)
		time.Sleep(backoff)
		backoff = time.Duration(float64(backoff) * 1.5)
	}
}

// seedGlobalOrgSpend seeds the global org level with every org's summed spend.
// period is the canonical period the summary was loaded for; levelPeriod is
// the org level's configured period name, which the tracker keys it by. The
// window is checked and written at one instant, so a period rollover between
// the two cannot put last period's spend into the new window.
func seedGlobalOrgSpend(tracker *budget.Tracker, period, levelPeriod string, summary *tenant.SpendSummary) {
	if summary == nil || len(summary.Orgs) == 0 {
		return
	}
	now := time.Now().UTC()
	start, err := time.Parse(time.RFC3339, summary.PeriodStart)
	if err != nil || summary.Period != period || !start.Equal(budget.PeriodStart(period, now)) {
		slog.Warn("global spend seed outside the current budget window", "period", period)
		return
	}
	var total float64
	perModel := make(map[string]float64)
	for _, org := range summary.Orgs {
		total += org.TotalSpend
		for model, spend := range org.PerModel {
			perModel[model] += spend
		}
	}
	tracker.SeedSpendAt("org", "", levelPeriod, now, total, perModel)
}
