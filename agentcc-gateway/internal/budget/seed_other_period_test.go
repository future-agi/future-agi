package budget

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// A node whose default period is daily has a key budgeted monthly. After a
// restart the monthly level is seeded from a summary read for the monthly
// period, and never from a summary of another period.

type periodSeeder interface {
	SeedSpendFor(period, level, key string, total float64, modelSpend map[string]float64)
}

type periodLister interface {
	OtherSeedPeriods() []string
}

func dailyDefaultMonthlyKey() *Tracker {
	return NewTracker(config.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "daily",
		Keys: map[string]config.BudgetLevelConfig{
			"monthly-key": {Limit: 10, Period: "monthly"},
			"daily-key":   {Limit: 10},
		},
	})
}

func TestMonthlyLevelIsSeededAfterRestartUnderADailyDefault(t *testing.T) {
	// Before the restart the key spent 9 of its monthly 10.
	before := dailyDefaultMonthlyKey()
	before.RecordSpend("", "", "monthly-key", "m", nil, 9)

	after := dailyDefaultMonthlyKey()
	seeder, ok := any(after).(periodSeeder)
	if !ok {
		t.Fatal("the tracker has no period-aware seed: a monthly level under a daily default can never be seeded and restarts counting from zero")
	}
	seeder.SeedSpendFor("monthly", "key", "monthly-key", 9, nil)
	if got, _ := after.GetSpend("key", "monthly-key"); got != 9 {
		t.Fatalf("monthly key after restart and a monthly seed = %v, want 9", got)
	}
	if r := after.CheckBudget("", "", "monthly-key", "m", nil); r.Allowed && r.Remaining > 1.0001 {
		t.Fatalf("monthly key with 9 of 10 spent has remaining %v, want 1", r.Remaining)
	}
	after.RecordSpend("", "", "monthly-key", "m", nil, 2)
	if r := after.CheckBudget("", "", "monthly-key", "m", nil); r.Allowed {
		t.Fatal("monthly key over its monthly limit after a seeded restart is still allowed")
	}
}

func TestDailySummaryNeverSeedsAMonthlyLevel(t *testing.T) {
	tr := dailyDefaultMonthlyKey()
	tr.SeedSpend("key", "monthly-key", 9, nil)
	if got, _ := tr.GetSpend("key", "monthly-key"); got != 0 {
		t.Fatalf("monthly key seeded from the daily summary = %v, want 0", got)
	}
	if seeder, ok := any(tr).(periodSeeder); ok {
		seeder.SeedSpendFor("daily", "key", "monthly-key", 9, nil)
		if got, _ := tr.GetSpend("key", "monthly-key"); got != 0 {
			t.Fatalf("monthly key seeded by a daily-period seed = %v, want 0", got)
		}
		seeder.SeedSpendFor("monthly", "key", "daily-key", 9, nil)
		if got, _ := tr.GetSpend("key", "daily-key"); got != 0 {
			t.Fatalf("daily key seeded by a monthly-period seed = %v, want 0", got)
		}
	}
}

func TestOtherSeedPeriodsListsTheDistinctNonDefaultPeriods(t *testing.T) {
	tr := dailyDefaultMonthlyKey()
	lister, ok := any(tr).(periodLister)
	if !ok {
		t.Fatal("the tracker cannot list the periods of its levels other than the default: the start-up seed cannot know to read a monthly summary")
	}
	got := lister.OtherSeedPeriods()
	if len(got) != 1 || got[0] != "monthly" {
		t.Fatalf("other seed periods = %v, want [monthly]", got)
	}
}
