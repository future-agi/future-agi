package redisstate

import (
	"context"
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
			reserve("a", two, -2, 0)
			reserve("d", two, -1, 0)
			finish("b", two, true) // sent: it stays counted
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
	if len(store.runs) != 1 || store.order.Len() != 1 || len(store.rates) != 0 {
		t.Fatalf("kept %d runs, %d in order, %d windows, want 1, 1, 0", len(store.runs), store.order.Len(), len(store.rates))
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
