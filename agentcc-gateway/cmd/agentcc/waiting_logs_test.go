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
	"strings"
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
	if _, err := redis.logs.Put(ctx, batch); err != nil {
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
		if _, err := store.Put(context.Background(), batch); err != nil {
			t.Fatal(err)
		}
	}
}

// deliverWaitingLogs starts a gateway's deliveries: 50 ms for a batch, each of one
// call of waitingOrg that costs 1.
func deliverWaitingLogs(t *testing.T, logs *logspool.Store, plane *periodPlane) {
	t.Helper()
	intake := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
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
				ctx := context.Background()
				deliverWaitingLogs(t, logs, plane)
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

// No call is held for a budget that is set after the start, so what was spent has
// to count soon, also while many logs are delivered. Of these, 20 are recorded.
func TestABudgetSetDuringTheDeliveriesCountsWhatWasSpent(t *testing.T) {
	const many = 300
	for name, tc := range map[string]struct {
		limit  float64
		within time.Duration
	}{
		"used up by what is recorded":     {10, 2 * time.Second},
		"used up with the logs that wait": {200, 8 * time.Second},
	} {
		for _, change := range []string{"a new budget", "a monthly budget made daily"} {
			t.Run(name+", "+change, func(t *testing.T) {
				t.Parallel()
				ctx := context.Background()
				c, prefix := seedRedis(t)
				logs := logspool.NewStore(c, prefix, "monthly", 0)
				plane := newPeriodPlane(t)
				plane.spent[waitingOrg] = 20
				plane.takes = 100 * time.Millisecond
				orgs := map[string]*tenant.BudgetsConfig{waitingOrg: {}}
				if change != "a new budget" {
					orgs[waitingOrg] = blocking(1000, "monthly")
				}
				g := bootGateway(t, plane, gatewayRedis{counters: redisstate.NewBudgetStore(c, prefix+"budget:"), logs: logs},
					config.BudgetsConfig{DefaultPeriod: "monthly"}, orgs)
				g.seeder.run()
				g.waitForTheEnd()
				manyWaitingLogs(t, logs, waitingOrg, many)
				deliverWaitingLogs(t, logs, plane)
				waitFor(t, "the first delivery", 10*time.Second, func() bool {
					left, err := logs.Waiting(ctx)
					return err == nil && len(left) < many
				})
				g.push(waitingOrg, blocking(tc.limit, "daily"))
				start := time.Now()
				g.orgs.orgChanged(waitingOrg)
				waitFor(t, "the budget to be used up", 30*time.Second, func() bool { return g.call(waitingOrg, "") == spentCall })
				took := time.Since(start)
				left, err := logs.Waiting(ctx)
				if took > tc.within || err != nil || len(left) < many/3 {
					t.Errorf("the budget was used up after %s, when %d of %d batches waited (%v)", took, len(left), many, err)
				}
				waitFor(t, "the waiting logs to count", 20*time.Second, func() bool {
					got, _, _ := g.seeder.redisBudgetStore.GetSpend(waitingOrg, "org", "", "daily")
					return got == many+20
				})
				if n := plane.count("daily " + waitingOrg); n > 3 {
					t.Errorf("the spend of the org was read %d times", n)
				}
			})
		}
	}
}

// A gateway of an earlier version does not give the lease up for a read. The
// recorded spend counts at once all the same, and the logs once they are in it.
func TestABudgetSetDuringDeliveriesThatDoNotPauseCountsWhatIsRecorded(t *testing.T) {
	ctx := context.Background()
	redis, _, _ := fourWaitingCalls(t)
	plane := newPeriodPlane(t)
	plane.spent[waitingOrg] = 5
	g := bootGateway(t, plane, redis, config.BudgetsConfig{DefaultPeriod: "monthly"}, map[string]*tenant.BudgetsConfig{waitingOrg: {}})
	g.seeder.run()
	g.waitForTheEnd()
	lease, err := redis.logs.Acquire(ctx)
	if err != nil || lease == nil {
		t.Fatalf("no lease: %v", err)
	}
	release := logspool.Keep(lease)
	defer release()
	second := make(chan struct{})
	answerSecond := sync.OnceFunc(func() { close(second) })
	defer answerSecond()
	plane.during = func(read string, n int) func() {
		switch {
		case read == "daily "+waitingOrg && n == 1:
			names, err := redis.logs.Waiting(ctx)
			if err != nil || len(names) != 1 {
				t.Errorf("the logs %v wait (%v), want one batch", names, err)
				return nil
			}
			id, _, _ := strings.Cut(names[0], "@")
			if err := lease.Delivered(ctx, id); err != nil {
				t.Error(err)
			}
			return func() { plane.spent[waitingOrg] = 9 }
		case read == "daily "+waitingOrg && n == 2:
			<-second
		}
		return nil
	}
	g.push(waitingOrg, blocking(4, "daily"))
	g.orgs.orgChanged(waitingOrg)
	g.waitForCall(waitingOrg, spentCall)
	answerSecond()
	waitFor(t, "the delivered logs to count", 10*time.Second, func() bool {
		got, _, _ := redis.counters.GetSpend(waitingOrg, "org", "", "daily")
		return got == 9
	})
}

// A gateway of an earlier version does not mark the logs that it sends. They can be
// in the recorded spend while they still wait, and count once all the same.
func TestLogsThatAnOlderGatewayIsSendingCountOnce(t *testing.T) {
	ctx := context.Background()
	redis, _, _ := fourWaitingCalls(t)
	plane := newPeriodPlane(t)
	plane.spent[waitingOrg] = 5
	g := bootGateway(t, plane, redis, config.BudgetsConfig{DefaultPeriod: "monthly"}, map[string]*tenant.BudgetsConfig{waitingOrg: {}})
	g.seeder.run()
	g.waitForTheEnd()
	lease, err := redis.logs.Acquire(ctx)
	if err != nil || lease == nil {
		t.Fatalf("no lease: %v", err)
	}
	release := sync.OnceFunc(logspool.Keep(lease))
	defer release()
	plane.during = func(read string, n int) func() {
		if read != "daily "+waitingOrg || n != 1 {
			return nil
		}
		names, err := redis.logs.Waiting(ctx)
		if err != nil || len(names) != 1 {
			t.Errorf("the logs %v wait (%v), want one batch", names, err)
			return nil
		}
		plane.spent[waitingOrg] = 9 // they have arrived, and the answer comes later
		return func() {
			time.AfterFunc(300*time.Millisecond, func() {
				id, _, _ := strings.Cut(names[0], "@")
				if err := lease.Delivered(ctx, id); err != nil {
					t.Error(err)
				}
				release()
			})
		}
	}
	g.push(waitingOrg, blocking(20, "daily"))
	g.orgs.orgChanged(waitingOrg)
	waitFor(t, "the org's spend", 20*time.Second, func() bool {
		g.orgs.mu.Lock()
		defer g.orgs.mu.Unlock()
		return len(g.orgs.running) == 0
	})
	if got, _, _ := redis.counters.GetSpend(waitingOrg, "org", "", "daily"); got != 9 {
		t.Errorf("counted %v, 9 are spent", got)
	}
}

func TestNoLogsAreDeliveredDuringAReadAfterTheStart(t *testing.T) {
	redis, _, _ := fourWaitingCalls(t)
	plane := newPeriodPlane(t)
	plane.spent[waitingOrg] = 0
	g := bootGateway(t, plane, redis, config.BudgetsConfig{DefaultPeriod: "monthly"}, map[string]*tenant.BudgetsConfig{waitingOrg: {}})
	g.seeder.run()
	g.waitForTheEnd()
	plane.during = func(string, int) func() {
		if lease, err := redis.logs.Acquire(context.Background()); err != nil || lease != nil {
			t.Errorf("logs can be delivered during the read (%v)", err)
		}
		return nil
	}
	g.push(waitingOrg, blocking(4, "daily"))
	g.orgs.orgChanged(waitingOrg)
	g.waitForCall(waitingOrg, spentCall)
}

// Several gateways that start at once must not wait for each other when no logs
// wait: one of them would have the lease for as long as its reads take.
func TestAReadWaitsForNoLeaseWhenNoLogsWait(t *testing.T) {
	c, prefix := seedRedis(t)
	logs := logspool.NewStore(c, prefix, "monthly", 0)
	lease, err := logs.Acquire(context.Background())
	if err != nil || lease == nil {
		t.Fatalf("no lease: %v", err)
	}
	defer lease.Release(context.Background())
	plane := newPeriodPlane(t)
	plane.spent[waitingOrg] = 1
	g := bootGateway(t, plane, gatewayRedis{logs: logs}, config.BudgetsConfig{DefaultPeriod: "monthly"},
		map[string]*tenant.BudgetsConfig{waitingOrg: blocking(6, "daily")})
	start := time.Now()
	g.seeder.run()
	g.waitForCall(waitingOrg, "served")
	if took := time.Since(start); took > pauseWait/2 {
		t.Errorf("a call was held for %s", took)
	}
}

func TestThePauseLastsUntilTheLastReadEnds(t *testing.T) {
	redis, _, _ := fourWaitingCalls(t)
	waiting, ctx := newWaitingLogs(redis.logs, seedSpoolKey, 0), context.Background()
	first, second := waiting.pause(ctx, true, false), waiting.pause(ctx, true, false)
	first.resume()
	if lease, err := redis.logs.Acquire(ctx); err != nil || lease != nil {
		t.Errorf("logs can be delivered during the second read (%v)", err)
	}
	second.resume()
	if lease, err := redis.logs.Acquire(ctx); err != nil || lease == nil {
		t.Errorf("logs cannot be delivered after both reads (%v)", err)
	}
}

// Reads that follow each other without a gap, as when the control plane takes logs
// but answers no read, must not keep the logs from it.
func TestReadsLeaveTheDeliveriesTheirTurn(t *testing.T) {
	redis, _, _ := fourWaitingCalls(t)
	waiting := newWaitingLogs(redis.logs, seedSpoolKey, 0)
	waiting.pauses.turn, waiting.pauses.deliveries = 300*time.Millisecond, 200*time.Millisecond
	ctx, stop := context.WithCancel(context.Background())
	var reads sync.WaitGroup
	t.Cleanup(func() { stop(); reads.Wait() })
	for i := range 3 {
		reads.Go(func() {
			time.Sleep(time.Duration(i) * 20 * time.Millisecond)
			for ctx.Err() == nil {
				p := waiting.pause(ctx, true, false)
				time.Sleep(60 * time.Millisecond)
				p.resume()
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
func (h batchReads) ProcessPipelineHook(next goredis.ProcessPipelineHook) goredis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []goredis.Cmder) error {
		for _, cmd := range cmds {
			h.see(cmd)
		}
		return next(ctx, cmds)
	}
}
func (h batchReads) ProcessHook(next goredis.ProcessHook) goredis.ProcessHook {
	return func(ctx context.Context, cmd goredis.Cmder) error {
		h.see(cmd)
		return next(ctx, cmd)
	}
}
func (h batchReads) see(cmd goredis.Cmder) {
	if args := cmd.Args(); cmd.Name() == "hmget" && args[1] == h.key {
		h.n.Add(int64(len(args) - 2))
	}
}
