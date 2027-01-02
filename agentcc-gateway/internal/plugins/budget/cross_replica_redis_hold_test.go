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

// sharedReplicas are n gateway replicas on one Redis with one key budget.
func sharedReplicas(t *testing.T, n int, level *tenant.BudgetLevelConfig, estimate Estimator) []*Plugin {
	t.Helper()
	prefix := crossReplicaPrefix(t, crossReplicaRedisClient(t))
	cfg := keyBudget(level)
	replicas := make([]*Plugin, n)
	for i := range replicas {
		replicas[i] = New(nil, testPricing(), false, testTenantStore(holdRulesOrg, cfg))
		replicas[i].SetRedisBudget(redisstate.NewBudgetStore(crossReplicaRedisClient(t), prefix))
		replicas[i].SetAdmissionEstimator(estimate)
	}
	return replicas
}

// sharedBurst sends n calls at once over the replicas and returns the
// admitted ones. Every refusal must ask for a retry: nothing is spent yet.
func sharedBurst(t *testing.T, replicas []*Plugin, n int, model string) []*models.RequestContext {
	t.Helper()
	var (
		mu       sync.Mutex
		admitted []*models.RequestContext
		wg       sync.WaitGroup
	)
	start := make(chan struct{})
	for i := range n {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			rc := holdRulesRC(model)
			res := replicas[i%len(replicas)].ProcessRequest(context.Background(), rc)
			mu.Lock()
			defer mu.Unlock()
			if res.Error == nil {
				admitted = append(admitted, rc)
			} else if res.Error.Code != "budget_throttled" || res.Error.RetryAfterSec < 1 {
				t.Errorf("refused with %s, Retry-After %d; want budget_throttled", res.Error.Code, res.Error.RetryAfterSec)
			}
		}()
	}
	close(start)
	wg.Wait()
	return admitted
}

func sharedSpend(t *testing.T, p *Plugin) float64 {
	t.Helper()
	total, _, ok := p.redisBudget.GetSpend(holdRulesOrg, "key", holdRulesKey, "daily")
	if !ok {
		t.Fatal("ledger not readable")
	}
	return total
}

func TestThreeReplicasPricedBurst(t *testing.T) {
	replicas := sharedReplicas(t, 3, &tenant.BudgetLevelConfig{Limit: 1}, fixedEstimate(0.25))
	admitted := sharedBurst(t, replicas, 48, "m")
	if len(admitted) != 4 {
		t.Fatalf("admitted %d of 48 at $0.25 under $1, want 4", len(admitted))
	}
	for i, rc := range admitted {
		settle(replicas[i%3], rc, "0.25")
	}
	if got := sharedSpend(t, replicas[0]); got > 1 {
		t.Errorf("spent $%v of $1", got)
	}
}

func TestThreeReplicasPerModelOnlyBurst(t *testing.T) {
	replicas := sharedReplicas(t, 3, &tenant.BudgetLevelConfig{PerModelAlone: true, PerModel: map[string]float64{"dear": 1}}, fixedEstimate(0.25))
	if got := len(sharedBurst(t, replicas, 48, "dear")); got != 4 {
		t.Fatalf("admitted %d of 48 under a $1 model limit, want 4", got)
	}
}

// Calls with no estimate hold the default each, over all replicas and before
// any of them has settled.
func TestThreeReplicasUnestimatedCalls(t *testing.T) {
	replicas := sharedReplicas(t, 3, &tenant.BudgetLevelConfig{Limit: 1}, stateEstimate(Unestimated))
	for _, p := range replicas {
		p.SetDefaultHold(0.125)
	}
	if admitted := sharedBurst(t, replicas, 30, "scan"); len(admitted) != 8 {
		t.Fatalf("admitted %d of 30, want the 8 whose holds fit the limit", len(admitted))
	}
}

// budgets.admission_estimate refuses a chat call it has no estimate for, and no
// other endpoint's.
func TestUnestimatedCallsUnderAdmissionEstimate(t *testing.T) {
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		cfg := keyBudget(&tenant.BudgetLevelConfig{Limit: 100})
		cfg.AdmissionEstimate = true
		p := build(cfg, stateEstimate(Unestimated))
		for _, endpoint := range []string{"transcription", "translation", "ocr"} {
			rc := holdRulesRC("scan")
			rc.EndpointType = endpoint
			admit(t, p, rc) // stays in flight
		}
		if err := refuse(t, p, holdRulesRC("m")); err.Code != "budget_unenforceable" {
			t.Errorf("chat with no estimate: code = %s, want budget_unenforceable", err.Code)
		}
	})
}

// Strict admission refuses a call for what it may cost. A call whose cost
// nothing tells is not refused for its default hold: alone, it passes, and so
// does its move to such a model.
func TestLoneUnestimatedCallUnderAdmissionEstimate(t *testing.T) {
	estimate := func(_ context.Context, rc *models.RequestContext, a Attempt) CallEstimate {
		if a.Model == "" {
			a.Model = rc.Model
		}
		if a.Model == "listed" {
			return CallEstimate{State: Estimated, USD: 0.01, Model: a.Model}
		}
		return CallEstimate{State: Unestimated, Model: a.Model}
	}
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		cfg := keyBudget(&tenant.BudgetLevelConfig{Limit: 0.05})
		cfg.AdmissionEstimate = true
		p := build(cfg, estimate)
		p.SetDefaultHold(0.1)
		call := func(model string) *models.RequestContext {
			rc := holdRulesRC(model)
			rc.EndpointType = "transcription"
			return rc
		}
		first := admit(t, p, call("by-the-second"))
		wantRetry(t, refuse(t, p, call("by-the-second")))
		settle(p, first, "0.01")

		moved := admit(t, p, call("listed"))
		if err := moveTo(p, moved, "by-the-second"); err != nil {
			t.Fatalf("the move of a lone call was refused: %s", err.Message)
		}
		wantRetry(t, refuse(t, p, call("listed")))
	})
}

// The default rule on the shared ledger: a lone call larger than the limit
// passes on one replica, and the next one waits on another.
func TestLoneCallAcrossReplicas(t *testing.T) {
	replicas := sharedReplicas(t, 2, &tenant.BudgetLevelConfig{Limit: 0.02}, fixedEstimate(1.28))
	first := admit(t, replicas[0], holdRulesRC("m"))
	wantRetry(t, refuse(t, replicas[1], holdRulesRC("m")))
	settle(replicas[0], first, "0.01")
	settle(replicas[1], admit(t, replicas[1], holdRulesRC("m")), "0.02")
	if err := refuse(t, replicas[0], holdRulesRC("m")); err.Code != "org_budget_exceeded" {
		t.Errorf("code = %s, want org_budget_exceeded", err.Code)
	}
}
