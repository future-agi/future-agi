package budget

import (
	"context"
	"fmt"
	"os"
	"strconv"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// These tests run two budget plugins, each with its own Redis client the way
// two gateway pods have, against one real Redis. They prove that the shared
// BudgetStore holds keep the pods together within a hard budget, which a fake
// in-memory hold backend cannot show. Gateway CI sets TEST_REDIS_ADDR (a
// redis:7 service), so they always run there; a run that names a Redis it
// cannot reach fails instead of skipping.

func crossReplicaRedisClient(t *testing.T) *redisstate.Client {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set; Gateway CI sets it to its Redis service")
	}
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, DB: db, Timeout: 2 * time.Second})
	if err != nil {
		t.Fatalf("TEST_REDIS_ADDR=%s set but Redis is unreachable: %v", addr, err)
	}
	t.Cleanup(func() { _ = client.Close() })
	return client
}

// crossReplicaPrefix returns a per-test key prefix and deletes its keys when
// the test ends, so runs sharing one Redis never see each other's spend.
func crossReplicaPrefix(t *testing.T, client *redisstate.Client) string {
	t.Helper()
	prefix := fmt.Sprintf("test:ome1885:%d:%d:budget:", time.Now().UnixNano(), crossReplicaSeq.Add(1))
	t.Cleanup(func() {
		_ = client.Do(func(rdb redis.UniversalClient) error {
			ctx := context.Background()
			iter := rdb.Scan(ctx, 0, prefix+"*", 200).Iterator()
			for iter.Next(ctx) {
				rdb.Del(ctx, iter.Val())
			}
			return iter.Err()
		})
	})
	return prefix
}

var crossReplicaSeq atomic.Int64

const crossReplicaKeyID = "key_ome1885_cross_replica"

// crossReplicaPlugin is one gateway replica: its own plugin, its own Redis
// client, and the budget store under prefix. A $1.00 daily hard key budget;
// every call is estimated at $0.25, so at most 4 calls fit in flight.
func crossReplicaPlugin(t *testing.T, prefix string) *Plugin {
	t.Helper()
	store := testTenantStore("org-1885", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "daily",
		Keys: map[string]*tenant.BudgetLevelConfig{
			crossReplicaKeyID: {
				Limit:  1.00,
				Period: "daily",
				Action: tenant.BudgetActionBlock,
			},
		},
	})
	p := New(nil, testPricing(), false, store)
	p.SetRedisBudget(redisstate.NewBudgetStore(crossReplicaRedisClient(t), prefix))
	p.SetAdmissionEstimator(fixedEstimate(0.25))
	return p
}

func crossReplicaRC() *models.RequestContext {
	return makeRC("openai/gpt-4o-mini", "openrouter", map[string]string{
		"key_org_id":    "org-1885",
		"auth_key_id":   crossReplicaKeyID,
		"auth_key_name": "ome1885-cross-replica",
	})
}

// burst sends n concurrent requests, alternating between replicas, and
// returns the admitted request contexts and the refused count.
func burst(t *testing.T, replicas []*Plugin, n int) ([]*models.RequestContext, int) {
	t.Helper()
	var (
		mu       sync.Mutex
		admitted []*models.RequestContext
		refused  atomic.Int32
		wg       sync.WaitGroup
	)
	start := make(chan struct{})
	for i := 0; i < n; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			<-start
			rc := crossReplicaRC()
			res := replicas[idx%len(replicas)].ProcessRequest(context.Background(), rc)
			if res.Error != nil {
				if res.Error.Status != 429 {
					t.Errorf("call %d: status = %d, want 429", idx, res.Error.Status)
				}
				refused.Add(1)
				return
			}
			mu.Lock()
			admitted = append(admitted, rc)
			mu.Unlock()
		}(i)
	}
	close(start)
	wg.Wait()
	return admitted, int(refused.Load())
}

func TestOME1885_TwoReplicasOnOneRedisNeverOvershootHardBudget(t *testing.T) {
	shared := crossReplicaPrefix(t, crossReplicaRedisClient(t))
	replicas := []*Plugin{crossReplicaPlugin(t, shared), crossReplicaPlugin(t, shared)}

	// 1. A burst across both replicas admits exactly $1.00 / $0.25 = 4 calls.
	admitted, refused := burst(t, replicas, 16)
	if len(admitted) != 4 || refused != 12 {
		t.Fatalf("burst over two replicas: admitted %d, refused %d; want 4 and 12 (a $1.00 hard budget at $0.25 a call)", len(admitted), refused)
	}

	// 2. Calls that end without a response (client gone, provider error)
	// release their holds through the request finalizers on every replica.
	for _, rc := range admitted {
		rc.RunFinalizers()
	}
	admitted, refused = burst(t, replicas, 16)
	if len(admitted) != 4 || refused != 12 {
		t.Fatalf("after finalizers released the holds: admitted %d, refused %d; want 4 and 12", len(admitted), refused)
	}

	// 3. Settle the admitted calls at $0.25 each: $1.00 is now spent in the
	// shared ledger, so neither replica admits another call.
	for i, rc := range admitted {
		rc.Metadata["cost"] = "0.25"
		rc.Response = &models.ChatCompletionResponse{}
		replicas[i%len(replicas)].ProcessResponse(context.Background(), rc)
		rc.RunFinalizers()
	}
	for i, p := range replicas {
		if res := p.ProcessRequest(context.Background(), crossReplicaRC()); res.Error == nil {
			t.Fatalf("replica %d admitted a call after the shared $1.00 hard budget was spent", i)
		}
	}
}

// Negative control: the same burst on two replicas that do not share a
// ledger admits 4 calls on each, $2.00 against the $1.00 limit. This is the
// overshoot the shared holds above prevent.
func TestOME1885_ReplicasWithoutSharedLedgerOvershoot(t *testing.T) {
	client := crossReplicaRedisClient(t)
	replicas := []*Plugin{
		crossReplicaPlugin(t, crossReplicaPrefix(t, client)),
		crossReplicaPlugin(t, crossReplicaPrefix(t, client)),
	}
	admitted, _ := burst(t, replicas, 16)
	if len(admitted) != 8 {
		t.Fatalf("separate ledgers: admitted %d, want 8 (4 per replica)", len(admitted))
	}
	for _, rc := range admitted {
		rc.RunFinalizers()
	}
}
