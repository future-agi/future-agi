package budget

import (
	"context"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type redisParityHoldBackend struct {
	mu    sync.Mutex
	spend map[string]float64
	holds map[string]map[string]float64
}

func newRedisParityHoldBackend() *redisParityHoldBackend {
	return &redisParityHoldBackend{
		spend: make(map[string]float64),
		holds: make(map[string]map[string]float64),
	}
}

func (b *redisParityHoldBackend) bucket(org, level, key, period string) string {
	return org + "|" + level + "|" + key + "|" + period
}

func (b *redisParityHoldBackend) RecordSpend(org, level, key, period, _ string, cost float64) (float64, bool) {
	b.mu.Lock()
	defer b.mu.Unlock()
	k := b.bucket(org, level, key, period)
	b.spend[k] += cost
	return b.spend[k], true
}

func (b *redisParityHoldBackend) GetSpend(org, level, key, period string) (float64, map[string]float64, bool) {
	b.mu.Lock()
	defer b.mu.Unlock()
	k := b.bucket(org, level, key, period)
	return b.spend[k], map[string]float64{}, true
}

func (b *redisParityHoldBackend) ReserveHold(org, level, key, period, _, holdID string, amount, limit, _ float64, _ time.Duration) (float64, bool, bool) {
	b.mu.Lock()
	defer b.mu.Unlock()
	k := b.bucket(org, level, key, period)
	spent := b.spend[k]
	var held float64
	for _, v := range b.holds[k] {
		held += v
	}
	if limit > 0 {
		if spent+held >= limit {
			return spent + held, false, true
		}
		if held > 0 && spent+held+amount > limit {
			return spent + held, false, true
		}
	}
	if b.holds[k] == nil {
		b.holds[k] = make(map[string]float64)
	}
	b.holds[k][holdID] = amount
	return spent + held + amount, true, true
}

func (b *redisParityHoldBackend) ReleaseHold(org, level, key, period, _, holdID string) bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	k := b.bucket(org, level, key, period)
	delete(b.holds[k], holdID)
	return true
}

func TestRedisBudgetHold_SecondPodNonChatCallsAdmittedSequentially(t *testing.T) {
	shared := newRedisParityHoldBackend()
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		Org: &tenant.BudgetLevelConfig{
			Limit:  100.0,
			Period: "monthly",
			Action: tenant.BudgetActionBlock,
		},
	})

	// Pod A records one $0.0001 chat call.
	shared.RecordSpend("org-1", "org", "", "monthly", "gpt-4o", 0.0001)

	// Pod B is a fresh process (observedMax == 0) using the same Redis store and
	// serving unpriced/non-chat embedding calls sequentially.
	podB := New(nil, NewPricingLookup(map[string]modelPricing{}), false, store)
	podB.SetRedisBudget(shared)

	for i := 0; i < 3; i++ {
		rc := &models.RequestContext{
			Model:    "text-embedding-3-small",
			Metadata: map[string]string{"key_org_id": "org-1"},
		}
		res := podB.ProcessRequest(context.Background(), rc)
		if res.Error != nil {
			t.Fatalf("sequential call %d refused unexpectedly: %v", i+1, res.Error)
		}
		if got := podB.maxOrgHoldAmount(rc); got >= 100.0 {
			t.Fatalf("call %d hold amount = %v, want < full limit 100.0 once spend > 0", i+1, got)
		}
		rc.RunFinalizers()
	}
}

func TestRedisBudgetHold_SmallBudgetSingleCallAdmittedAndConcurrentRefusedCleanly(t *testing.T) {
	shared := newRedisParityHoldBackend()
	store := testTenantStore("org-small", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		Org: &tenant.BudgetLevelConfig{
			Limit:  0.02,
			Period: "monthly",
			Action: tenant.BudgetActionBlock,
		},
	})

	p := New(nil, testPricing(), false, store)
	p.SetRedisBudget(shared)
	p.SetAdmissionEstimator(fixedEstimate(0.05))

	// First solitary call on $0.02 budget with $0 spent must be admitted.
	rc1 := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-small"})
	res1 := p.ProcessRequest(context.Background(), rc1)
	if res1.Error != nil {
		t.Fatalf("solitary small-budget call refused: %v", res1.Error)
	}
	defer rc1.RunFinalizers()

	// Concurrent second call while rc1 is still in flight must be refused on a
	// second replica without claiming the budget is exhausted until reset.
	p2 := New(nil, testPricing(), false, store)
	p2.SetRedisBudget(shared)
	p2.SetAdmissionEstimator(fixedEstimate(0.05))
	rc2 := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-small"})
	res2 := p2.ProcessRequest(context.Background(), rc2)
	if res2.Error == nil {
		rc2.RunFinalizers()
		t.Fatal("expected concurrent second call to be refused while first hold is active")
	}
	if res2.Error.Status != 429 {
		t.Fatalf("status = %d, want 429", res2.Error.Status)
	}
	if strings.Contains(res2.Error.Message, "budget is exhausted until it resets") {
		t.Fatalf("refusal message should not claim budget exhaustion: %q", res2.Error.Message)
	}
	if res2.Error.Refusal == nil || !res2.Error.Refusal.Retryable {
		t.Fatalf("expected retryable refusal for temporary in-flight hold, got %+v", res2.Error.Refusal)
	}
}
