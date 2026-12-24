package main

// Request logs that wait in Redis are not in the control plane's answer yet, so
// their spend is added to it. They can be delivered at any time, also while the
// gateway asks: each call is then still counted once.

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	goredis "github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	loggingplugin "github.com/futureagi/agentcc-gateway/internal/plugins/logging"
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
		// A read that holds calls has the lease of the deliveries. It can lose it.
		if err := c.Redis().Del(ctx, prefix+"logspool:v1:lease").Err(); err != nil {
			t.Error(err)
		}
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

// manyWaitingLogs spools n batches of one call each, that costs 1.
func manyWaitingLogs(t *testing.T, store *logspool.Store, org string, n int) {
	t.Helper()
	for i := range n {
		entry, _ := json.Marshal(map[string]any{
			"request_id": fmt.Sprint("req-", i), "timestamp": time.Now().UTC(), "model": "m-1", "cost": 1,
			"metadata": map[string]string{"key_org_id": org},
		})
		batch, _, err := logspool.NewBatch(seedSpoolKey, time.Now(), []json.RawMessage{entry}, nil)
		if err != nil {
			t.Fatal(err)
		}
		if _, _, err := store.Put(context.Background(), batch); err != nil {
			t.Fatal(err)
		}
	}
}

// An organization with room in its budget must not wait until all logs of an
// outage are delivered, be it by the gateway that starts or by another one.
func TestCallsAreServedWhileManyWaitingLogsAreDelivered(t *testing.T) {
	const many = 300 // the other gateway delivers 200 of them without a break
	for _, deliveredBy := range []string{"the gateway that starts", "another gateway"} {
		for _, period := range []string{"monthly", "daily"} {
			t.Run(period+", by "+deliveredBy, func(t *testing.T) {
				t.Parallel()
				c, prefix := seedRedis(t)
				logs := logspool.NewStore(c, prefix, "monthly", 0)
				manyWaitingLogs(t, logs, waitingOrg, many)
				plane := newPeriodPlane(t)
				plane.spent[waitingOrg] = 0
				intake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
					plane.set(func() { plane.spent[waitingOrg]++ })
					time.Sleep(50 * time.Millisecond)
				}))
				t.Cleanup(intake.Close)
				flusher := loggingplugin.NewLogFlusher(intake.URL, "secret", time.Hour, 100)
				flusher.SetSpool(logs, seedSpoolKey)
				ctx, stop := context.WithCancel(context.Background())
				var running sync.WaitGroup
				running.Go(func() { flusher.Run(ctx) })
				t.Cleanup(func() { stop(); running.Wait() })
				if deliveredBy == "another gateway" {
					waitFor(t, "the first delivery", 10*time.Second, func() bool {
						left, err := logs.Waiting(ctx)
						return err == nil && len(left) < many
					})
				}
				g := bootGateway(t, plane, gatewayRedis{counters: redisstate.NewBudgetStore(c, prefix+"budget:"), logs: logs},
					config.BudgetsConfig{DefaultPeriod: "monthly"}, map[string]*tenant.BudgetsConfig{waitingOrg: blocking(many+1, period)})
				g.seeder.run()
				g.waitForCall(waitingOrg, "served")
				left, err := logs.Waiting(ctx)
				if err != nil || len(left) < many/2 {
					t.Errorf("a call was served when %d of %d batches waited (%v)", len(left), many, err)
				}
				if n := plane.count(period); n > 2 {
					t.Errorf("the %s spend was read %d times", period, n)
				}
				if got, _, _ := g.seeder.redisBudgetStore.GetSpend(waitingOrg, "org", "", period); got != many {
					t.Errorf("the counter in Redis = %v, want %v", got, many)
				}
				waitFor(t, "another delivery", 10*time.Second, func() bool {
					now, err := logs.Waiting(ctx)
					return err == nil && len(now) < len(left)
				})
			})
		}
	}
}

func TestThePauseLastsUntilTheLastReadEnds(t *testing.T) {
	redis, _, _ := fourWaitingCalls(t)
	waiting, ctx := newWaitingLogs(redis.logs, seedSpoolKey, 0), context.Background()
	first := waiting.pause(ctx)
	second := waiting.pause(ctx)
	first()
	if lease, err := redis.logs.Acquire(ctx); err != nil || lease != nil {
		t.Errorf("logs can be delivered during the second read (%v)", err)
	}
	second()
	if lease, err := redis.logs.Acquire(ctx); err != nil || lease == nil {
		t.Errorf("logs cannot be delivered after both reads (%v)", err)
	}
}

// Reads that follow each other without a gap, as when the control plane takes logs
// but answers no read, must not keep the logs from it.
func TestReadsLeaveTheDeliveriesTheirTurn(t *testing.T) {
	turn, gap := pauseTurn, deliveryTurn
	pauseTurn, deliveryTurn = 300*time.Millisecond, 200*time.Millisecond
	t.Cleanup(func() { pauseTurn, deliveryTurn = turn, gap })
	redis, _, _ := fourWaitingCalls(t)
	waiting := newWaitingLogs(redis.logs, seedSpoolKey, 0)
	ctx, stop := context.WithCancel(context.Background())
	var reads sync.WaitGroup
	t.Cleanup(func() { stop(); reads.Wait() })
	for i := range 3 {
		reads.Go(func() {
			time.Sleep(time.Duration(i) * 20 * time.Millisecond)
			for ctx.Err() == nil {
				resume := waiting.pause(ctx)
				time.Sleep(60 * time.Millisecond)
				resume()
			}
		})
	}
	time.Sleep(100 * time.Millisecond)
	if lease, err := redis.logs.Acquire(ctx); err != nil || lease != nil {
		t.Fatalf("logs can be delivered during the reads (%v)", err)
	}
	for range 2 {
		waitFor(t, "a delivery", 5*time.Second, func() bool {
			time.Sleep(50 * time.Millisecond)
			lease, err := redis.logs.Acquire(ctx)
			if err != nil || lease == nil {
				return false
			}
			lease.Release(ctx)
			return true
		})
	}
}

// Each org with a budget reads its spend when its settings arrive, all at once.
func TestManyOrgsReadTheWaitingLogsOnce(t *testing.T) {
	const orgs, batches = 60, 20
	c, prefix := seedRedis(t)
	logs := logspool.NewStore(c, prefix, "monthly", 0)
	manyWaitingLogs(t, logs, waitingOrg, batches)
	var reads atomic.Int64
	c.Redis().AddHook(batchReads{key: prefix + "logspool:v1:b", n: &reads})
	plane := newPeriodPlane(t)
	budgets := map[string]*tenant.BudgetsConfig{waitingOrg: blocking(100, "daily")}
	for i := range orgs {
		budgets[fmt.Sprint("org-", i)] = blocking(100, "daily")
	}
	g := bootGateway(t, plane, gatewayRedis{logs: logs}, config.BudgetsConfig{DefaultPeriod: "monthly"}, budgets)
	for org := range budgets {
		g.orgs.orgChanged(org)
	}
	g.seeder.run()
	waitFor(t, "every org's read", 20*time.Second, func() bool {
		g.orgs.mu.Lock()
		defer g.orgs.mu.Unlock()
		return len(g.orgs.running) == 0
	})
	if got := reads.Load(); got != batches {
		t.Errorf("%d batches were read for %d orgs, want each of the %d once", got, len(budgets), batches)
	}
}

// batchReads counts the spooled batches that are read.
type batchReads struct {
	key string
	n   *atomic.Int64
}

func (batchReads) DialHook(next goredis.DialHook) goredis.DialHook { return next }
func (batchReads) ProcessPipelineHook(next goredis.ProcessPipelineHook) goredis.ProcessPipelineHook {
	return next
}
func (h batchReads) ProcessHook(next goredis.ProcessHook) goredis.ProcessHook {
	return func(ctx context.Context, cmd goredis.Cmder) error {
		if args := cmd.Args(); cmd.Name() == "hmget" && args[1] == h.key {
			h.n.Add(int64(len(args) - 2))
		}
		return next(ctx, cmd)
	}
}
