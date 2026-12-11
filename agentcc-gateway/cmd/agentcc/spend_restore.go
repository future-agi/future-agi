package main

import (
	"cmp"
	"context"
	"log/slog"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type periodFetch struct {
	done    chan struct{}
	summary *tenant.SpendSummary
}

// spendPeriodCache deduplicates startup spend-summary fetches per canonical
// period so the default seed, global org seed, and on-demand tenant period
// loads issue at most one fetch per period.
type spendPeriodCache struct {
	load func(period string) *tenant.SpendSummary

	mu    sync.Mutex
	calls map[string]*periodFetch
}

func newSpendPeriodCache(load func(period string) *tenant.SpendSummary) *spendPeriodCache {
	return &spendPeriodCache{
		load:  load,
		calls: make(map[string]*periodFetch),
	}
}

func (c *spendPeriodCache) get(period string) *tenant.SpendSummary {
	period = budget.CanonicalPeriod(period)
	c.mu.Lock()
	call, ok := c.calls[period]
	if !ok {
		call = &periodFetch{done: make(chan struct{})}
		c.calls[period] = call
	}
	c.mu.Unlock()

	if !ok {
		func() {
			defer close(call.done)
			call.summary = c.load(period)
		}()
		return call.summary
	}
	<-call.done
	return call.summary
}

// startStartupSpendSeed wires on-demand per-period tenant spend loading into
// restore and starts the background default-period (and optional global org)
// startup seed.
func startStartupSpendSeed(
	ctx context.Context,
	budgets config.BudgetsConfig,
	tracker *budget.Tracker,
	restore *budgetplugin.StartupRestore,
	load func(ctx context.Context, period string) *tenant.SpendSummary,
) <-chan struct{} {
	cache := newSpendPeriodCache(func(period string) *tenant.SpendSummary {
		return load(ctx, period)
	})
	defaultPeriod := budget.CanonicalPeriod(budgets.DefaultPeriod)
	restore.SetPeriodLoader(func(period string) {
		go func() {
			restore.RestorePeriod(period, cache.get(period))
		}()
	}, defaultPeriod)

	done := make(chan struct{})
	go func() {
		defer close(done)
		// loadSpendSummary retries with backoff and returns nil once retries
		// are exhausted; RestorePeriod releases orgs waiting on defaultPeriod.
		// Restore runs before any second global load so tenant restores for
		// defaultPeriod are not delayed by it.
		summary := cache.get(defaultPeriod)
		restore.RestorePeriod(defaultPeriod, summary)

		// The global levels are seeded only when they are enabled, so no
		// second summary is loaded for them otherwise.
		if !budgets.Enabled {
			return
		}
		// The global org level is one counter for all orgs: seed it with
		// their summed spend over its own period. seedGlobalOrgSpend skips
		// a nil summary and one that is not for the current window.
		if org := budgets.Org; org != nil {
			levelPeriod := cmp.Or(org.Period, budgets.DefaultPeriod, "monthly")
			globalPeriod := budget.CanonicalPeriod(levelPeriod)
			globalSummary := summary
			if globalPeriod != defaultPeriod {
				globalSummary = cache.get(globalPeriod)
				restore.RestorePeriod(globalPeriod, globalSummary)
			}
			seedGlobalOrgSpend(tracker, globalPeriod, levelPeriod, globalSummary)
		}
	}()
	return done
}

func loadSpendSummary(ctx context.Context, url, token, period string) *tenant.SpendSummary {
	backoff := 2 * time.Second
	const maxAttempts = 5
	for attempt := 1; ; attempt++ {
		if ctx.Err() != nil {
			return nil
		}
		reqCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
		summary, err := tenant.SyncSpendFromControlPlane(reqCtx, url, token, period)
		cancel()
		if err == nil {
			return summary
		}
		if ctx.Err() != nil {
			return nil
		}
		if attempt == maxAttempts {
			slog.Error("spend seed exhausted retries", "period", period, "error", err)
			return nil
		}
		slog.Warn("spend seed failed, retrying", "attempt", attempt, "period", period, "backoff", backoff, "error", err)
		timer := time.NewTimer(backoff)
		select {
		case <-ctx.Done():
			timer.Stop()
			return nil
		case <-timer.C:
		}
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
