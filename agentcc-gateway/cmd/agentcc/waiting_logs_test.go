package main

// Request logs that wait in Redis are not in the control plane's answer yet, so
// their spend is added to it. They can be delivered at any time, also while the
// gateway asks: each call is then still counted once.

import (
	"context"
	"encoding/json"
	"fmt"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const waitingOrg = "org-waiting-logs"

// fourWaitingCalls is a gateway's Redis with the logs of four calls that cost 1
// each and wait to be delivered, what delivers them, and what makes them
// unreadable.
func fourWaitingCalls(t *testing.T) (redis gatewayRedis, deliver, spoil func()) {
	t.Helper()
	return waitingCallsOf(t, time.Now().UTC())
}

// waitingCallsOf is fourWaitingCalls for calls that started then.
func waitingCallsOf(t *testing.T, started time.Time) (redis gatewayRedis, deliver, spoil func()) {
	t.Helper()
	c, prefix := seedRedis(t)
	redis = gatewayRedis{counters: redisstate.NewBudgetStore(c, prefix+"budget:"), logs: logspool.NewStore(c, prefix, "monthly", 0)}
	var logs []json.RawMessage
	for i := range 4 {
		entry, _ := json.Marshal(map[string]any{
			"request_id": fmt.Sprint("req-", i), "timestamp": started, "model": "m-1", "cost": 1,
			"metadata": map[string]string{"key_org_id": waitingOrg},
		})
		logs = append(logs, entry)
	}
	batch, _, err := logspool.NewBatch(seedSpoolKey, time.Now(), logs, nil)
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	if _, _, err := redis.logs.Put(ctx, batch); err != nil {
		t.Fatal(err)
	}
	spoil = func() {
		if err := c.Redis().Set(ctx, prefix+"logspool:v1:b", "not the logs", 0).Err(); err != nil {
			t.Fatal(err)
		}
	}
	return redis, func() {
		lease, err := redis.logs.Acquire(ctx)
		if err != nil || lease == nil {
			t.Errorf("no lease to deliver the logs: %v", err)
			return
		}
		defer lease.Release(ctx)
		if err := lease.Delivered(ctx, batch.ID); err != nil {
			t.Error(err)
		}
	}, spoil
}

// waitingCases are when the four logs are delivered, relative to the first read
// of read, and what is then spent of a limit of 6.
func waitingCases(plane *periodPlane, read string, deliver func()) map[string]struct {
	during func(n int) func()
	spent  float64
} {
	recorded := func() { deliver(); plane.spent[waitingOrg] = 4 }
	first := func(f func() func()) func(int) func() {
		return func(n int) func() {
			if n != 1 {
				return nil
			}
			return f()
		}
	}
	return map[string]struct {
		during func(n int) func()
		spent  float64
	}{
		"delivered after a first read that failed": {func(n int) func() {
			if n == 1 {
				recorded()
				delete(plane.down, read)
			}
			return nil
		}, 4},
		"delivered during the read and counted by it":     {first(func() func() { recorded(); return nil }), 4},
		"delivered during the read and not counted by it": {first(func() func() { return recorded }), 4},
		"not delivered": {first(func() func() { plane.spent[waitingOrg] = 2; return nil }), 6},
	}
}

func TestWaitingLogsAreCountedOnceInEveryPeriod(t *testing.T) {
	for _, period := range []string{"monthly", "daily", "weekly", "total"} {
		for _, name := range []string{"delivered after a first read that failed", "delivered during the read and counted by it",
			"delivered during the read and not counted by it", "not delivered"} {
			t.Run(period+", "+name, func(t *testing.T) {
				redis, deliver, _ := fourWaitingCalls(t)
				plane := newPeriodPlane(t)
				plane.spent[waitingOrg] = 0
				tc := waitingCases(plane, period, deliver)[name]
				plane.down[period] = name == "delivered after a first read that failed"
				plane.during = func(read string, n int) func() {
					if read != period {
						return nil
					}
					return tc.during(n)
				}
				g := bootGateway(t, plane, redis, config.BudgetsConfig{DefaultPeriod: "monthly"},
					map[string]*tenant.BudgetsConfig{waitingOrg: blocking(6, period)})
				g.seeder.run()
				want := "served"
				if tc.spent >= 6 {
					want = spentCall
				}
				g.waitForCall(waitingOrg, want)
				if got, _, _ := redis.counters.GetSpend(waitingOrg, "org", "", period); got != tc.spent {
					t.Errorf("the counter in Redis = %v, want %v", got, tc.spent)
				}
			})
		}
	}
}

// An org's own read ends its hold, so it has to count the waiting logs too.
func TestAnOrgsOwnReadCountsTheWaitingLogsOnce(t *testing.T) {
	for _, name := range []string{"delivered during the read and counted by it", "not delivered"} {
		t.Run(name, func(t *testing.T) {
			redis, deliver, _ := fourWaitingCalls(t)
			plane := newPeriodPlane(t, "daily")
			plane.spent[waitingOrg] = 0
			own := "daily " + waitingOrg
			tc := waitingCases(plane, own, deliver)[name]
			plane.during = func(read string, n int) func() {
				if read != own {
					return nil
				}
				return tc.during(n)
			}
			g := bootGateway(t, plane, redis, config.BudgetsConfig{DefaultPeriod: "monthly"},
				map[string]*tenant.BudgetsConfig{waitingOrg: blocking(6, "daily")})
			g.seeder.run()
			g.want("before its own read", map[string]string{waitingOrg: heldCall})
			g.orgs.orgChanged(waitingOrg)
			want := "served"
			if tc.spent >= 6 {
				want = spentCall
			}
			g.waitForCall(waitingOrg, want)
			if got, _, _ := redis.counters.GetSpend(waitingOrg, "org", "", "daily"); got != tc.spent {
				t.Errorf("the counter in Redis = %v, want %v", got, tc.spent)
			}
		})
	}
}

// Logs that are listed but cannot be read hold no budget: the recorded spend is
// used without them, as it was before.
func TestWaitingLogsThatCannotBeReadHoldNoBudget(t *testing.T) {
	for _, period := range []string{"monthly", "daily"} {
		t.Run(period, func(t *testing.T) {
			redis, _, spoil := fourWaitingCalls(t)
			spoil()
			plane := newPeriodPlane(t)
			plane.spent[waitingOrg] = 2
			g := bootGateway(t, plane, redis, config.BudgetsConfig{DefaultPeriod: "monthly"},
				map[string]*tenant.BudgetsConfig{waitingOrg: blocking(6, period)})
			done := make(chan struct{})
			go func() { g.seeder.run(); close(done) }()
			t.Cleanup(func() { g.stop(); waitClosed(t, "the seed", done) })
			g.waitForCall(waitingOrg, "served")
			if n := plane.count(period); n != 1 {
				t.Errorf("the %s spend was read %d times, want once", period, n)
			}
		})
	}
}
