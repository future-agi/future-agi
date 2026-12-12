package main

import (
	"cmp"
	"context"
	"errors"
	"log/slog"
	"math/rand/v2"
	"net"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type spendFetch func(context.Context, string) (*tenant.SpendSummary, error)

// startSyncWorkers joins both sources of startup floor writes before shutdown.
func startSyncWorkers(ctx context.Context, restore *budgetplugin.StartupRestore, configsLoaded <-chan struct{}, syncConfigs func(), loadSnapshots func() bool, spendComplete func()) <-chan struct{} {
	done := make(chan struct{})
	go func() {
		defer close(done)
		snapshots := make(chan struct{})
		var workers sync.WaitGroup
		workers.Go(syncConfigs)
		workers.Go(func() {
			if loadSnapshots() {
				close(snapshots)
			}
		})
		restore.RunSharedFloors(ctx, snapshots, configsLoaded, func() {
			slog.Info("spend sync completed")
			spendComplete()
		})
		workers.Wait()
	}()
	return done
}

func closeRedisAfterSync(ctx context.Context, workers <-chan struct{}, closeRedis func() error) {
	if workers != nil {
		select {
		case <-workers:
		case <-ctx.Done():
		}
	}
	_ = closeRedis()
}

// runSpendSeed shares a snapshot for matching periods and retries distinct
// periods independently. Tenant shared writes are joined by RunSharedFloors.
func runSpendSeed(ctx context.Context, budgets config.BudgetsConfig, tracker *budget.Tracker, restore func(*tenant.SpendSummary), fetch spendFetch) bool {
	load := func(period string) *tenant.SpendSummary {
		return loadSpendSummary(ctx, period, fetch, rand.N[time.Duration])
	}
	period := budget.CanonicalPeriod(budgets.DefaultPeriod)
	restoreTenant := func() *tenant.SpendSummary {
		summary := load(period)
		if summary != nil {
			restore(summary)
		}
		return summary
	}

	var summary *tenant.SpendSummary
	if org := budgets.Org; budgets.Enabled && org != nil {
		levelPeriod := cmp.Or(org.Period, budgets.DefaultPeriod, "monthly")
		globalPeriod := budget.CanonicalPeriod(levelPeriod)
		seedGlobal := func(global *tenant.SpendSummary) bool {
			for delay := 2 * time.Second; ctx.Err() == nil; delay = min(2*delay, 30*time.Second) {
				if global == nil || !global.CurrentAt(time.Now()) {
					global = load(globalPeriod)
					if global == nil {
						return false
					}
				}
				if seedGlobalOrgSpend(tracker, globalPeriod, levelPeriod, global) {
					return true
				}
				select {
				case <-ctx.Done():
					return false
				case <-time.After(delay):
				}
			}
			return false
		}
		if globalPeriod == period {
			summary = restoreTenant()
			if summary == nil || !seedGlobal(summary) {
				return false
			}
		} else {
			globalDone := make(chan bool, 1)
			go func() { globalDone <- seedGlobal(nil) }()
			summary = restoreTenant()
			if !<-globalDone {
				return false
			}
		}
	} else {
		summary = restoreTenant()
	}
	if summary == nil {
		return false
	}
	slog.Info("spend snapshots loaded", "orgs", len(summary.Orgs), "period", period)
	return true
}

func loadSpendSummary(ctx context.Context, period string, fetch spendFetch, randN func(time.Duration) time.Duration) *tenant.SpendSummary {
	const maxBackoff = 30 * time.Second
	backoff := 2 * time.Second
	start := time.Now()
	nextWarn := start.Add(2 * time.Minute)
	for attempt := 1; ctx.Err() == nil; attempt++ {
		reqCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
		summary, err := fetch(reqCtx, period)
		cancel()
		now := time.Now()
		outcome, status := spendSeedOutcome(summary, period, err, now)
		slog.Info("spend seed attempt", "period", period, "attempt", attempt, "outcome", outcome, status)
		if ctx.Err() != nil {
			return nil
		}
		if outcome == "success" {
			return summary
		}

		low, high := backoff-backoff/10, min(maxBackoff, backoff+backoff/10)
		wait := low + randN(high-low)
		if !now.Before(nextWarn) {
			slog.Warn("spend seed still failing", "period", period, "attempt", attempt,
				"outcome", outcome, status, "failing_for", now.Sub(start), "retry_in", wait)
			nextWarn = now.Add(5 * time.Minute)
		}
		timer := time.NewTimer(wait)
		select {
		case <-ctx.Done():
			timer.Stop()
			return nil
		case <-timer.C:
		}
		backoff = min(2*backoff, maxBackoff)
	}
	return nil
}

func spendSeedOutcome(summary *tenant.SpendSummary, period string, err error, now time.Time) (string, slog.Attr) {
	var status slog.Attr
	if err != nil {
		category := "fetch"
		var failure *tenant.SpendSyncError
		if errors.As(err, &failure) {
			category = failure.Category
			if failure.StatusCode != 0 {
				status = slog.Int("http_status", failure.StatusCode)
			}
		}
		var netErr net.Error
		if errors.As(err, &netErr) && netErr.Timeout() {
			category = "timeout"
		}
		return category, status
	}
	switch {
	case summary == nil:
		return "empty_summary", status
	case summary.Orgs == nil:
		return "missing_orgs", status
	case summary.Period != period:
		return "period_mismatch", status
	case !summary.CurrentAt(now):
		return "stale_window", status
	default:
		return "success", status
	}
}

// seedGlobalOrgSpend seeds the global org level with every org's summed spend.
// period is the canonical period the summary was loaded for; levelPeriod is
// the org level's configured period name, which the tracker keys it by. The
// window is checked and written at one instant, so a period rollover between
// the two cannot put last period's spend into the new window. A current,
// explicitly empty map needs no write.
func seedGlobalOrgSpend(tracker *budget.Tracker, period, levelPeriod string, summary *tenant.SpendSummary) bool {
	if summary == nil || summary.Orgs == nil {
		return false
	}
	now := time.Now().UTC()
	if summary.Period != period || !summary.CurrentAt(now) {
		slog.Warn("global spend seed outside the current budget window", "period", period)
		return false
	}
	if len(summary.Orgs) == 0 {
		return true
	}
	var total float64
	perModel := make(map[string]float64)
	for _, org := range summary.Orgs {
		total += org.TotalSpend
		for model, spend := range org.PerModel {
			perModel[model] += spend
		}
	}
	return tracker.SeedSpendAt("org", "", levelPeriod, now, total, perModel)
}
