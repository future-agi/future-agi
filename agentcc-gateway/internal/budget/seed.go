package budget

import (
	"log/slog"
	"time"
)

// SeedSpend seeds the level's current window. For a validated snapshot,
// use SeedSpendAt so a rollover cannot change the target window.
func (t *Tracker) SeedSpend(level, key string, totalSpend float64, modelSpend map[string]float64) {
	if lb := t.lookupLevel(level, key); lb != nil {
		t.SeedSpendAt(level, key, lb.period, time.Now().UTC(), totalSpend, modelSpend)
	}
}

// SeedSpendAt restores only the validated window, even if a request has
// already advanced the counter to the next period.
func (t *Tracker) SeedSpendAt(level, key, period string, at time.Time, totalSpend float64, modelSpend map[string]float64) {
	lb := t.lookupLevel(level, key)
	if lb == nil || lb.period != period {
		return
	}

	lb.counter.mu.Lock()
	start := PeriodStart(period, at.UTC())
	if lb.counter.periodStart.After(start) {
		lb.counter.mu.Unlock()
		return
	}

	if lb.counter.periodStart.Before(start) {
		lb.counter.periodStart = start
		lb.counter.totalSpend = 0
		lb.counter.modelSpend = make(map[string]float64)
	}

	// The local counter is the fallback view used while the shared ledger is
	// unreadable, so it is seeded exactly as it is without a ledger.
	lb.counter.totalSpend = totalSpend
	for m, s := range modelSpend {
		lb.counter.modelSpend[m] = s
	}
	lb.counter.mu.Unlock()

	if backend, ok := t.durable.(interface {
		SeedSpendFloorAt(string, string, string, string, time.Time, float64, map[string]float64) bool
	}); ok {
		if level == "org" {
			key = ""
		}
		// Logs include video costs already in the shared ledger. Seed a floor, not
		// a second additive balance, and never erase a live reservation/receipt.
		backend.SeedSpendFloorAt("", "global_"+level, key, period, at, totalSpend, modelSpend)
	}

	slog.Info("budget seeded", "level", level, "key", key, "spend", totalSpend)
}
