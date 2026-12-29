package mcp

import (
	"context"
	"fmt"
	"os"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/oklog/ulid/v2"
)

// On the shared tool-call store (Redis Lua), concurrent calls of one run are
// admitted exactly up to the envelope cap, across guards (replicas), and a
// call that never ran gives its count back.
func TestRunGuardEnvelopeCapHoldsOnSharedRedis(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR required for the shared run counter")
	}
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, DB: 13})
	if err != nil {
		t.Fatal(err)
	}
	org := "rg-" + ulid.Make().String()
	t.Cleanup(func() {
		keys, err := client.Redis().Keys(context.Background(), "agentcc:mre:{"+org+"}:*").Result()
		if err == nil && len(keys) > 0 {
			client.Redis().Del(context.Background(), keys...)
		}
		client.Close()
	})
	replicas := []RunGuard{
		rgGuard(&rgStates{}, redisstate.NewToolCallBudgetStore(client)),
		rgGuard(&rgStates{}, redisstate.NewToolCallBudgetStore(client)),
	}
	cfg := rgOrg(t, `{"defaults":{"max_calls":5}}`, "")
	var admitted atomic.Int64
	var wg sync.WaitGroup
	for i := 0; i < 32; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			cc := rgCall(cfg, "run-shared", fmt.Sprintf("tc_%d", i))
			cc.Principal.OrgID = org
			d := replicas[i%2].Check(cc)
			if d == nil {
				admitted.Add(1)
				rgFinish(cc, true)
				return
			}
			if d.Code != CodeEnvelopeExceeded {
				t.Errorf("call %d: %+v", i, d)
			}
			rgFinish(cc, false)
		}(i)
	}
	wg.Wait()
	if admitted.Load() != 5 {
		t.Fatalf("admitted %d calls across replicas, want 5", admitted.Load())
	}
	keys, err := client.Redis().Keys(context.Background(), "agentcc:mre:{"+org+"}:run-shared:calls").Result()
	if err != nil || len(keys) != 1 {
		t.Fatalf("the envelope counter is not under redis.prefix: %v %v", keys, err)
	}

	// A fresh run: a call that never ran is voided and frees its slot.
	one := rgOrg(t, `{"defaults":{"max_calls":1}}`, "")
	first := rgCall(one, "run-void", "tc_void_1")
	first.Principal.OrgID = org
	if d := replicas[0].Check(first); d != nil {
		t.Fatal(d)
	}
	rgFinish(first, false)
	second := rgCall(one, "run-void", "tc_void_2")
	second.Principal.OrgID = org
	if d := replicas[1].Check(second); d != nil {
		t.Fatalf("a voided call kept its count: %+v", d)
	}
	rgFinish(second, true)
	third := rgCall(one, "run-void", "tc_void_3")
	third.Principal.OrgID = org
	if d := replicas[0].Check(third); d == nil || d.Code != CodeEnvelopeExceeded {
		t.Fatalf("an executed call must keep its count: %+v", d)
	}

	// warn: served past the cap and counted on Redis.
	warn := rgOrg(t, `{"defaults":{"max_calls":1},"on_breach":"warn"}`, "")
	for i := 0; i < 3; i++ {
		cc := rgCall(warn, "run-warn", fmt.Sprintf("tc_warn_%d", i))
		cc.Principal.OrgID = org
		if d := replicas[i%2].Check(cc); d != nil {
			t.Fatalf("warn call %d refused: %+v", i, d)
		}
		rgFinish(cc, true)
	}
	n, err := client.Redis().Get(context.Background(), "agentcc:mre:{"+org+"}:run-warn:calls").Int64()
	if err != nil || n != 3 {
		t.Fatalf("warned run counted %d (%v), want 3", n, err)
	}
}
