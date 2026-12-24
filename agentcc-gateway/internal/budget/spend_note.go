package budget

import (
	"maps"
	"sync"
	"time"
)

// SpendNote is what a counter had counted when it was noted. A read of the
// recorded spend that has all of that can then lower the counter (LowerTo).
type SpendNote struct {
	Level, Key string

	mu     *sync.Mutex // guards what the pointers point to
	start  *time.Time
	total  *float64
	models *map[string]float64

	notedStart  time.Time
	notedTotal  float64
	notedModels map[string]float64
}

// NewSpendNote notes a counter: the start of its period, its total and that of
// each model, all under mu.
func NewSpendNote(level, key string, mu *sync.Mutex, start *time.Time, total *float64, models *map[string]float64) SpendNote {
	mu.Lock()
	defer mu.Unlock()
	return SpendNote{Level: level, Key: key, mu: mu, start: start, total: total, models: models,
		notedStart: *start, notedTotal: *total, notedModels: maps.Clone(*models)}
}

// LowerTo takes from the counter what it had, when it was noted, above the
// recorded spend of the period that began at start. What it counted since stays. A
// counter of another period, and a model that models does not name, stay as they
// are.
func (n SpendNote) LowerTo(start time.Time, total float64, models map[string]float64) {
	n.mu.Lock()
	defer n.mu.Unlock()
	if !n.notedStart.Equal(start) || !n.start.Equal(start) {
		return
	}
	*n.total -= max(0, n.notedTotal-total)
	for model, spend := range models {
		if above := n.notedModels[model] - spend; above > 0 {
			(*n.models)[model] -= above
		}
	}
}

// NoteSpend notes each of the node's own counters.
func (t *Tracker) NoteSpend() []SpendNote {
	var notes []SpendNote
	note := func(level, key string, lb *levelBudget) {
		if lb != nil {
			c := &lb.counter
			notes = append(notes, NewSpendNote(level, key, &c.mu, &c.periodStart, &c.totalSpend, &c.modelSpend))
		}
	}
	note("org", "", t.org)
	for level, budgets := range map[string]map[string]*levelBudget{"team": t.teams, "user": t.users, "key": t.keys, "tag": t.tags} {
		for key, lb := range budgets {
			note(level, key, lb)
		}
	}
	return notes
}
