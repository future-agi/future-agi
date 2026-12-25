package budget

import (
	"math"
	"math/rand/v2"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// A counter with seeds in doubt shows the largest of what it would show without any
// of these logs and with those of each seed alone, whatever comes in between.
func TestACounterWithSeedsInDoubt(t *testing.T) {
	for run := range uint64(300) {
		r := rand.New(rand.NewPCG(run, 1))
		var d Doubts
		total, models := 0.0, map[string]float64{}
		type line struct{ seeded, twice float64 }
		sure, open, last := 0.0, map[uint64]*line{}, uint64(0)
		for step := range 40 {
			cost := float64(r.IntN(50))
			switch r.IntN(5) {
			case 0, 1: // a call
				total += cost
				models["m"] += cost
				sure += cost
				for _, l := range open {
					l.seeded += cost
				}
			case 2: // a seed without doubt
				to := cost * 10
				d.Raise(&total, models, Spend{Total: to, Models: map[string]float64{"m": to}}, 0)
				sure = max(sure, to)
			case 3: // one with
				to := cost * 10
				last++
				d.Raise(&total, models, Spend{Total: to, Models: map[string]float64{"m": to}}, last)
				open[last] = &line{seeded: to}
			case 4: // what is known of one
				for id, l := range open {
					l.twice = max(l.twice, min(cost*5, l.seeded))
					settled := r.IntN(2) == 0
					d.Lower(&total, models, id, Spend{Total: l.twice, Models: map[string]float64{"m": l.twice}}, settled)
					if settled {
						sure = max(sure, l.seeded-l.twice)
						delete(open, id)
					}
					break
				}
			}
			want := sure
			for _, l := range open {
				want = max(want, l.seeded-l.twice)
			}
			if math.Abs(total-want) > 1e-6 || math.Abs(models["m"]-want) > 1e-6 {
				t.Fatalf("run %d, step %d: the counter shows %v and %v for the model, want %v", run, step, total, models["m"], want)
			}
		}
	}
}

func TestADoubtOfAnEndedPeriodChangesNothing(t *testing.T) {
	tracker := NewTracker(config.BudgetsConfig{DefaultPeriod: "daily", Org: &config.BudgetLevelConfig{Limit: 100}})
	now := time.Now().UTC()
	tracker.SeedDoubt(1, "daily", "org", "", now, Spend{Total: 9})
	tracker.SeedDoubt(2, "monthly", "org", "", now, Spend{Total: 50})
	if got, _ := tracker.GetSpend("org", ""); got != 9 {
		t.Fatalf("the day counts %v, want 9: another period's spend is not its own", got)
	}
	tracker.SeedSpendAt("org", "", "daily", now.AddDate(0, 0, 1), 7, nil)
	tracker.LowerDoubt(1, func(string, string) Spend { return Spend{Total: 5} }, true)
	if got := tracker.org.counter.totalSpend; got != 7 {
		t.Errorf("the next day counts %v, want 7", got)
	}
}

// A day ends while logs of it are in doubt. The calls of the next day are not
// lowered for them.
func TestADoubtOfAnEndedPeriodDoesNotLowerTheNextOne(t *testing.T) {
	tracker := NewTracker(config.BudgetsConfig{DefaultPeriod: "daily", Org: &config.BudgetLevelConfig{Limit: 100}})
	tracker.SeedDoubt(1, "daily", "org", "", time.Now().UTC(), Spend{Total: 9, Models: map[string]float64{"m": 9}})
	c := &tracker.org.counter
	c.periodStart = c.periodStart.AddDate(0, 0, -1)
	tracker.RecordSpend("", "", "", "m", nil, 7)
	tracker.LowerDoubt(1, func(string, string) Spend { return Spend{Total: 5, Models: map[string]float64{"m": 5}} }, true)
	if total, models := tracker.GetSpend("org", ""); total != 7 || models["m"] != 7 {
		t.Errorf("the next day counts %v and %v for the model, want 7", total, models["m"])
	}
}

// The logs have the model under the name of its provider too, and a limit for one
// model of the gateway's own budgets does not (NodeModel).
func TestADoubtCountsForAModelUnderEitherName(t *testing.T) {
	tracker := NewTracker(config.BudgetsConfig{DefaultPeriod: "daily", Org: &config.BudgetLevelConfig{Limit: 100, PerModel: map[string]float64{"m": 10}}})
	inDoubt := Spend{Total: 9, Models: map[string]float64{"openai/m": 5, "m": 4}}
	tracker.SeedDoubt(1, "daily", "org", "", time.Now().UTC(), inDoubt)
	if _, models := tracker.GetSpend("org", ""); models["m"] != 9 {
		t.Errorf("the model counts %v, want 9", models)
	}
	tracker.LowerDoubt(1, func(string, string) Spend { return inDoubt }, true)
	if _, models := tracker.GetSpend("org", ""); models["m"] != 0 {
		t.Errorf("the model counts %v once all of it counted twice, want 0", models)
	}
}
