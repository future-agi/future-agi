package redisstate

import (
	"bytes"
	"context"
	"fmt"
	"log/slog"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// Both stores answer the same script of calls the same way. The Redis half
// skips without TEST_REDIS_ADDR.
func TestToolCallCountsAgree(t *testing.T) {
	stores := map[string]func(t *testing.T) (ToolCallCounts, string){
		"memory": func(*testing.T) (ToolCallCounts, string) { return NewMemoryToolCallCounts(), "" },
		"redis": func(t *testing.T) (ToolCallCounts, string) {
			client, prefix := r7Client(t)
			return NewToolCallBudgetStore(client), prefix
		},
	}
	for name, open := range stores {
		t.Run(name, func(t *testing.T) {
			ctx := context.Background()
			store, prefix := open(t)
			key := func(s string) string { return prefix + "{org}:" + s + ":calls" }
			reserve := func(hold string, limits []ToolCallLimit, wantIndex int, wantRemaining int64) {
				t.Helper()
				index, remaining, err := store.Reserve(ctx, hold, limits, time.Hour)
				if err != nil || index != wantIndex || remaining != wantRemaining {
					t.Fatalf("Reserve(%s) = %d, %d, %v, want %d, %d", hold, index, remaining, err, wantIndex, wantRemaining)
				}
			}
			finish := func(hold string, limits []ToolCallLimit, executed bool) {
				t.Helper()
				if err := store.Finish(ctx, hold, limits, executed, time.Hour); err != nil {
					t.Fatal(err)
				}
			}

			two := []ToolCallLimit{{Key: key("two"), Limit: 2}}
			reserve("a", two, -1, 1)
			reserve("a", two, -2, 0) // the same call again
			reserve("b", two, -1, 0)
			reserve("c", two, 0, 0)
			finish("a", two, false) // never sent: its place is free again
			finish("a", two, false) // and is given back once
			reserve("d", two, -1, 0)
			finish("b", two, true) // sent: it stays counted
			reserve("b", two, -2, 0)
			reserve("e", two, 0, 0)

			run := key("tools")
			perTool := func(tool string, limit int64) []ToolCallLimit {
				return []ToolCallLimit{{Key: run, Limit: 3}, {Key: run + ":tool:" + tool, Limit: limit}}
			}
			reserve("a", perTool("x", 1), -1, 0)
			reserve("b", perTool("x", 1), 1, 0) // names the tool's limit
			reserve("c", perTool("y", 5), -1, 1)
			reserve("d", []ToolCallLimit{{Key: run, Limit: ToolCallNoLimit}}, -1, -1)
			reserve("e", perTool("y", 5), 0, 0) // counted without a limit too
			finish("a", perTool("x", 1), false)
			reserve("f", perTool("x", 1), -1, 0)

			rate := []ToolCallLimit{{Key: key("minute-key"), Limit: 1}, {Key: key("minute-tool"), Limit: 5}}
			if index, _, err := store.Rate(ctx, rate); err != nil || index != -1 {
				t.Fatalf("first call of the minute: %d, %v", index, err)
			}
			index, retry, err := store.Rate(ctx, rate)
			if err != nil || index != 0 || retry < 1 || retry > 60 {
				t.Fatalf("second call of the minute = %d, retry %d, %v, want limit 0 and a wait of 1 to 60 s", index, retry, err)
			}
			// Given back, the call has not used its minute, and not more than that.
			for range 2 {
				if err := store.GiveBack(ctx, rate[:1]); err != nil {
					t.Fatal(err)
				}
			}
			for n, want := range []int{-1, 0} {
				if index, _, err := store.Rate(ctx, rate[:1]); err != nil || index != want {
					t.Fatalf("call %d after the give back = %d, %v, want %d", n, index, err, want)
				}
			}
			// The refused call used nothing of the second limit.
			for n := range 5 {
				want := -1
				if n == 4 {
					want = 0
				}
				if index, _, err := store.Rate(ctx, rate[1:]); err != nil || index != want {
					t.Fatalf("call %d on the second limit = %d, %v, want %d", n, index, err, want)
				}
			}
		})
	}
}

// A caller can keep asking and be refused by a later check each time. Its run's
// state does not grow by the calls that were never sent.
func TestToolCallsThatWereNotSentLeaveNothingInTheRun(t *testing.T) {
	ctx, limits := context.Background(), func(key string) []ToolCallLimit {
		return []ToolCallLimit{{Key: key, Limit: 2}, {Key: key + ":tool:x", Limit: 2}}
	}
	refuse := func(t *testing.T, s ToolCallCounts, key string) {
		t.Helper()
		if index, _, err := s.Reserve(ctx, "sent", limits(key), time.Hour); err != nil || index != -1 {
			t.Fatal(index, err)
		}
		if err := s.Finish(ctx, "sent", limits(key), true, time.Hour); err != nil {
			t.Fatal(err)
		}
		for n := range 50 {
			hold := fmt.Sprintf("refused-%d", n)
			if index, _, err := s.Reserve(ctx, hold, limits(key), time.Hour); err != nil || index != -1 {
				t.Fatalf("call %d = %d, %v, want a place in the run", n, index, err)
			}
			if err := s.Finish(ctx, hold, limits(key), false, time.Hour); err != nil {
				t.Fatal(err)
			}
		}
	}
	t.Run("memory", func(t *testing.T) {
		s := NewMemoryToolCallCounts()
		refuse(t, s, "{org}:run:calls")
		if n := len(s.runs["{org}:run:calls"].Value.(*memoryRun).holds); n != 1 {
			t.Errorf("the run keeps %d calls, want the 1 that was sent", n)
		}
	})
	t.Run("redis", func(t *testing.T) {
		client, prefix := r7Client(t)
		key := prefix + "{org}:run:calls"
		refuse(t, NewToolCallBudgetStore(client), key)
		state, err := client.Redis().HGetAll(ctx, toolScopeKeys(key)[2]).Result()
		if err != nil {
			t.Fatal(err)
		}
		for field, value := range state {
			if value == "void" || value == "held" {
				t.Errorf("the run keeps %s = %s", field, value)
			}
		}
		if len(state) > 4 {
			t.Errorf("the run's state has %d fields: %v", len(state), state)
		}
	})
}

// A call can be counted in one minute and refused in the next. Its count goes back
// to the minute it was taken from, so the next one admits its limit and no more. A
// caller that hung up gets its count back too.
func TestToolCallGiveBackIsForTheMinuteOfTheCall(t *testing.T) {
	type store struct {
		ToolCallCounts
		key      string
		nextTurn func(t *testing.T) // ends the minute that runs
	}
	stores := map[string]func(t *testing.T) store{
		"memory": func(*testing.T) store {
			now, m := time.Now(), NewMemoryToolCallCounts()
			m.now = func() time.Time { return now }
			return store{m, "{org}:minute", func(*testing.T) { now = now.Add(toolRateWindow) }}
		},
		"redis": func(t *testing.T) store {
			client, prefix := r7Client(t)
			key := prefix + "{org}:minute"
			return store{NewToolCallBudgetStore(client), key, func(t *testing.T) {
				if err := client.Redis().PExpire(context.Background(), key, time.Millisecond).Err(); err != nil {
					t.Fatal(err)
				}
				time.Sleep(20 * time.Millisecond)
			}}
		},
	}
	for name, open := range stores {
		t.Run(name, func(t *testing.T) {
			s := open(t)
			ctx := context.Background()
			call := func() ([]ToolCallLimit, bool) {
				limits := []ToolCallLimit{{Key: s.key, Limit: 3}}
				index, _, err := s.Rate(ctx, limits)
				if err != nil {
					t.Fatal(err)
				}
				return limits, index == -1
			}
			served := func() (n int) {
				for range 5 {
					if _, ok := call(); ok {
						n++
					}
				}
				return n
			}
			giveBack := func(ctx context.Context, limits []ToolCallLimit) {
				if err := s.GiveBack(ctx, limits); err != nil {
					t.Fatal(err)
				}
			}

			var slow [][]ToolCallLimit
			for range 3 {
				limits, ok := call()
				if !ok {
					t.Fatal("a call within the limit was refused")
				}
				slow = append(slow, limits)
			}
			gone, hangUp := context.WithCancel(ctx)
			hangUp()
			giveBack(gone, slow[0])
			if n := served(); n != 1 {
				t.Fatalf("%d calls served after one was given back in its minute, want 1", n)
			}

			s.nextTurn(t)
			if n := served(); n != 3 {
				t.Fatalf("%d calls served in the next minute, want its 3", n)
			}
			for _, limits := range slow[1:] {
				giveBack(ctx, limits)
			}
			if n := served(); n != 0 {
				t.Fatalf("%d more calls served in the next minute after calls of the last one were given back", n)
			}
		})
	}
}

func TestMemoryToolCallCountsExpire(t *testing.T) {
	now := time.Now()
	store := NewMemoryToolCallCounts()
	store.now = func() time.Time { return now }
	ctx, one := context.Background(), []ToolCallLimit{{Key: "run", Limit: 1}}
	reserve := func(hold string) int {
		t.Helper()
		index, _, err := store.Reserve(ctx, hold, one, 10*time.Minute)
		if err != nil {
			t.Fatal(err)
		}
		return index
	}
	if got := reserve("a"); got != -1 {
		t.Fatalf("first call = %d", got)
	}
	// Each attempt keeps the run alive, a refused one too.
	for range 3 {
		now = now.Add(9 * time.Minute)
		if got := reserve("b"); got != 0 {
			t.Fatalf("call in a run that is still used = %d, want 0", got)
		}
	}
	now = now.Add(11 * time.Minute)
	if got := reserve("c"); got != -1 {
		t.Fatalf("call after the run was idle = %d, want a fresh run", got)
	}

	if index, _, _ := store.Rate(ctx, one); index != -1 {
		t.Fatalf("first call of the minute = %d", index)
	}
	now = now.Add(time.Minute)
	if index, _, _ := store.Rate(ctx, one); index != -1 {
		t.Fatalf("first call of the next minute = %d", index)
	}

	// What has expired does not stay in memory.
	now = now.Add(time.Hour)
	reserve("d")
	if len(store.runs) != 1 || len(store.orgs) != 1 || store.orgs[""].Len() != 1 || len(store.rates) != 0 {
		t.Fatalf("kept %d runs, %d in order, %d windows, want 1, 1, 0", len(store.runs), store.orgs[""].Len(), len(store.rates))
	}
}

func TestMemoryToolCallCountsForgetTheLongestIdleRun(t *testing.T) {
	store := NewMemoryToolCallCounts()
	store.max = 2
	reserve := func(run, hold string) int {
		t.Helper()
		index, _, err := store.Reserve(context.Background(), hold, []ToolCallLimit{{Key: run, Limit: 1}}, time.Hour)
		if err != nil {
			t.Fatal(err)
		}
		return index
	}
	reserve("one", "a")
	reserve("two", "a")
	reserve("one", "b") // used again
	reserve("three", "a")
	if got := reserve("one", "c"); got != 0 {
		t.Fatalf("the run used last lost its count: %d", got)
	}
	if got := reserve("two", "b"); got != -1 {
		t.Fatalf("the run idle for longest = %d, want a fresh one", got)
	}
}

// The places for runs are shared fairly: the runs of one organization never make
// the gateway forget those of another that keeps fewer.
func TestMemoryToolCallCountsKeepEachOrganizationsShare(t *testing.T) {
	var logs bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	t.Cleanup(func() { slog.SetDefault(previous) })

	now := time.Now()
	store := NewMemoryToolCallCounts()
	store.now, store.max = func() time.Time { return now }, 10
	reserve := func(org, run, hold string, limit int64) int {
		t.Helper()
		index, _, err := store.Reserve(context.Background(), hold, []ToolCallLimit{{Key: "mtb:{" + org + "}:" + run + ":calls", Limit: limit}}, time.Hour)
		if err != nil {
			t.Fatal(err)
		}
		return index
	}
	kept := func(org string) int {
		if runs := store.orgs[org]; runs != nil {
			return runs.Len()
		}
		return 0
	}
	for n := range 3 {
		reserve("small", fmt.Sprint("run-", n), "a", 1)
	}
	for n := range 50 {
		now = now.Add(time.Second)
		if got := reserve("large", fmt.Sprint("run-", n), "a", 1); got != -1 {
			t.Fatalf("first call of the run %d = %d", n, got)
		}
	}
	for n := range 3 {
		if got := reserve("small", fmt.Sprint("run-", n), "b", 1); got != 0 {
			t.Fatalf("run %d of the organization with fewer runs = %d: it lost its count", n, got)
		}
	}
	if kept("small") != 3 || kept("large") != 7 || len(store.runs) != 10 {
		t.Fatalf("kept %d and %d of %d runs, want 3 and 7 of 10", kept("small"), kept("large"), len(store.runs))
	}
	if got := reserve("large", "run-49", "b", 1); got != 0 {
		t.Fatalf("the run used last lost its count: %d", got)
	}

	// An organization that comes later gets its share too.
	for n := range 50 {
		reserve("late", fmt.Sprint("run-", n), "a", 1)
	}
	if kept("small") != 3 || kept("late") < 3 || kept("late") > 4 || len(store.runs) != 10 {
		t.Fatalf("kept %d, %d and %d of %d runs, want 3 and the rest shared", kept("small"), kept("large"), kept("late"), len(store.runs))
	}
	if n := strings.Count(logs.String(), "too many runs"); n != 1 {
		t.Fatalf("%d warnings in one minute, want 1:\n%s", n, logs.String())
	}
}

// A run is kept from its first admitted call on.
func TestMemoryToolCallCountsKeepNoRunOfRefusals(t *testing.T) {
	store := NewMemoryToolCallCounts()
	reserve := func(run, hold string, limit int64) int {
		t.Helper()
		index, _, err := store.Reserve(context.Background(), hold, []ToolCallLimit{{Key: "mtb:{org}:" + run + ":calls", Limit: limit}}, time.Hour)
		if err != nil {
			t.Fatal(err)
		}
		return index
	}
	for n := range 5 {
		if got := reserve(fmt.Sprint("run-", n), "a", 0); got != 0 {
			t.Fatalf("call at limit 0 = %d, want refused", got)
		}
	}
	if len(store.runs) != 0 || len(store.orgs) != 0 {
		t.Fatalf("kept %d runs of %d organizations, want none", len(store.runs), len(store.orgs))
	}
	// The limit raised, the refused calls were not counted.
	if got := reserve("run-0", "b", 1); got != -1 {
		t.Fatalf("first call under the raised limit = %d", got)
	}
	if got := reserve("run-0", "c", 1); got != 0 {
		t.Fatalf("second call under limit 1 = %d, want refused", got)
	}
}

// Many calls at once never pass the limit, in either of two organizations.
func TestMemoryToolCallCountsAdmitTheLimitAtOnce(t *testing.T) {
	const workers, calls, limit = 32, 50, 300
	store := NewMemoryToolCallCounts()
	var admitted [2]atomic.Int64
	var wait sync.WaitGroup
	for worker := range workers {
		wait.Add(1)
		go func() {
			defer wait.Done()
			org := worker % 2
			limits := []ToolCallLimit{{Key: fmt.Sprintf("mtb:{org-%d}:run:calls", org), Limit: limit}}
			for call := range calls {
				hold := fmt.Sprint(worker, "-", call)
				index, _, err := store.Reserve(context.Background(), hold, limits, time.Hour)
				if err != nil {
					t.Error(err)
				}
				if index == -1 {
					admitted[org].Add(1)
					if err := store.Finish(context.Background(), hold, limits, true, time.Hour); err != nil {
						t.Error(err)
					}
				}
			}
		}()
	}
	wait.Wait()
	for org := range admitted {
		if got := admitted[org].Load(); got != limit {
			t.Errorf("organization %d: %d calls admitted, want %d", org, got, limit)
		}
	}
}
