package redisstate

import (
	"testing"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
)

// What logs in doubt add to a shared counter is taken back once, whichever gateways
// put them in, and never more than they added.
func TestLogsInDoubtInASharedCounter(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()
	now := time.Now().UTC()
	prefix := "test:budget:doubt:" + now.Format("150405.000000") + ":"
	spend := func(n float64) budgetpkg.Spend {
		return budgetpkg.Spend{Total: n, Models: map[string]float64{"m": n}}
	}
	const a, b = 1, 2 // two gateways that start
	for name, tc := range map[string]struct {
		steps func(seed func(gateway uint64, in budgetpkg.DoubtIn, sure, all float64), lower func(gateway uint64, twice float64, last bool), call func(float64))
		want  float64
	}{
		"a new counter has them": {func(seed func(uint64, budgetpkg.DoubtIn, float64, float64), lower func(uint64, float64, bool), call func(float64)) {
			seed(a, budgetpkg.DoubtInNew, 10, 50)
			seed(b, budgetpkg.DoubtInNew, 10, 50)
			call(5)
		}, 55},
		"both gateways find the same": {func(seed func(uint64, budgetpkg.DoubtIn, float64, float64), lower func(uint64, float64, bool), call func(float64)) {
			seed(a, budgetpkg.DoubtInNew, 10, 50)
			seed(b, budgetpkg.DoubtInNew, 10, 50)
			lower(a, 30, false)
			lower(b, 30, false)
			lower(a, 40, true)
			lower(b, 40, true)
		}, 10},
		"none counts twice": {func(seed func(uint64, budgetpkg.DoubtIn, float64, float64), lower func(uint64, float64, bool), call func(float64)) {
			seed(a, budgetpkg.DoubtInAny, 10, 50)
			lower(a, 0, true)
		}, 50},
		"the second gateway adds what was in its memory": {func(seed func(uint64, budgetpkg.DoubtIn, float64, float64), lower func(uint64, float64, bool), call func(float64)) {
			seed(a, budgetpkg.DoubtInAny, 10, 50)
			seed(b, budgetpkg.DoubtInAny, 10, 70)
			lower(a, 40, true)
			lower(b, 40, true)
		}, 30},
		"the first gateway was killed": {func(seed func(uint64, budgetpkg.DoubtIn, float64, float64), lower func(uint64, float64, bool), call func(float64)) {
			seed(a, budgetpkg.DoubtInNew, 10, 50)
			call(5)
			seed(b, budgetpkg.DoubtInNew, 10, 50)
			lower(b, 40, true)
		}, 15},
		"a gateway that comes late takes nothing of a later seed": {func(seed func(uint64, budgetpkg.DoubtIn, float64, float64), lower func(uint64, float64, bool), call func(float64)) {
			seed(a, budgetpkg.DoubtInAny, 10, 50)
			seed(b, budgetpkg.DoubtInAny, 10, 50)
			lower(a, 40, true)
			seed(3, budgetpkg.DoubtInAny, 10, 30)
			lower(b, 40, true)
		}, 30},
		"a seed after a settled one is settled on its own": {func(seed func(uint64, budgetpkg.DoubtIn, float64, float64), lower func(uint64, float64, bool), call func(float64)) {
			seed(a, budgetpkg.DoubtInAny, 10, 50)
			lower(a, 40, true)
			seed(b, budgetpkg.DoubtInAny, 10, 30)
			lower(b, 20, true)
		}, 10},
		"a counter that has them already": {func(seed func(uint64, budgetpkg.DoubtIn, float64, float64), lower func(uint64, float64, bool), call func(float64)) {
			call(45)
			seed(a, budgetpkg.DoubtInAny, 10, 50)
			lower(a, 40, true)
		}, 45},
		"a counter of the default period stays":     {onlySeed(45, budgetpkg.DoubtInNew), 45},
		"a counter that counted more itself stays":  {onlySeed(45, budgetpkg.DoubtInBehind), 45},
		"a counter that is behind gets them":        {onlySeed(10, budgetpkg.DoubtInBehind), 50},
		"a counter that is behind at a start, too":  {onlySeed(45, budgetpkg.DoubtInAny), 50},
		"a counter that is above them is no higher": {onlySeed(60, budgetpkg.DoubtInAny), 60},
	} {
		t.Run(name, func(t *testing.T) {
			store := NewBudgetStore(client, prefix+t.Name()+":")
			tc.steps(func(gateway uint64, in budgetpkg.DoubtIn, sure, all float64) {
				if !store.SeedDoubt("org", "org", "", "monthly", now, in, gateway, spend(sure), spend(all)) {
					t.Fatal("not seeded")
				}
			}, func(gateway uint64, twice float64, last bool) {
				if !store.LowerDoubt("org", "org", "", "monthly", now, gateway, spend(twice), last) {
					t.Fatal("not lowered")
				}
			}, func(cost float64) {
				if _, ok := store.RecordSpend("org", "org", "", "monthly", "m", cost); !ok {
					t.Fatal("not recorded")
				}
			})
			if total, models, ok := store.GetSpend("org", "org", "", "monthly"); !ok || total != tc.want || models["m"] != tc.want {
				t.Errorf("the counter shows %v and %v for the model (%v), want %v", total, models["m"], ok, tc.want)
			}
		})
	}
}

func onlySeed(counted float64, in budgetpkg.DoubtIn) func(func(uint64, budgetpkg.DoubtIn, float64, float64), func(uint64, float64, bool), func(float64)) {
	return func(seed func(uint64, budgetpkg.DoubtIn, float64, float64), _ func(uint64, float64, bool), call func(float64)) {
		call(counted)
		seed(1, in, 10, 50)
	}
}
