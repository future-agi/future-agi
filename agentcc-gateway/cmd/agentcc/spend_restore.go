package main

import (
	"context"
	"log/slog"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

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

func seedGlobalOrgSpend(tracker *budget.Tracker, period string, summary *tenant.SpendSummary) {
	if summary == nil || len(summary.Orgs) == 0 {
		return
	}
	start, err := time.Parse(time.RFC3339, summary.PeriodStart)
	if err != nil || summary.Period != period || !start.Equal(budget.PeriodStart(period, time.Now().UTC())) {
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
	tracker.SeedSpend("org", "", total, perModel)
}
