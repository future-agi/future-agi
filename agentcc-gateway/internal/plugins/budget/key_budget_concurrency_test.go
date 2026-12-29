package budget

import (
	"context"
	"fmt"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestOME1801_KeyBudgetEnforcedByKeyID(t *testing.T) {
	const keyID = "key_64971f61278a4018be4c93f9195e13c9"
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "daily",
		Keys: map[string]*tenant.BudgetLevelConfig{
			keyID: {
				Limit:  0.00006,
				Period: "daily",
				Action: tenant.BudgetActionBlock,
			},
		},
	})
	p := New(nil, testPricing(), false, store)

	admitted := 0
	refused := 0
	for i := 0; i < 14; i++ {
		rc := makeRC("openai/gpt-4o-mini", "openrouter", map[string]string{
			"key_org_id":    "org-1",
			"auth_key_id":   keyID,
			"auth_key_name": "c7nea-id",
		})
		res := p.ProcessRequest(context.Background(), rc)
		if res.Error != nil {
			if res.Error.Status != 429 {
				t.Fatalf("call %d: status = %d, want 429 (%v)", i, res.Error.Status, res.Error)
			}
			refused++
			continue
		}
		admitted++
		rc.Metadata["cost"] = "0.00001"
		rc.Response = &models.ChatCompletionResponse{}
		p.ProcessResponse(context.Background(), rc)
	}

	if admitted != 6 {
		t.Fatalf("admitted = %d, want 6 (limit $0.00006 at $0.00001/call)", admitted)
	}
	if refused != 8 {
		t.Fatalf("refused = %d, want 8", refused)
	}
}

func TestOME1801_KeyBudgetEnforcedByKeyPrefix(t *testing.T) {
	const prefix = "sk-agentcc-abc123"
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "daily",
		Keys: map[string]*tenant.BudgetLevelConfig{
			prefix: {
				Limit:  0.00003,
				Period: "daily",
				Action: tenant.BudgetActionBlock,
			},
		},
	})
	p := New(nil, testPricing(), false, store)

	for i := 0; i < 3; i++ {
		rc := makeRC("openai/gpt-4o-mini", "openrouter", map[string]string{
			"key_org_id":      "org-1",
			"auth_key_id":     "key_other",
			"auth_key_name":   "prefix-key",
			"auth_key_prefix": prefix,
		})
		if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
			t.Fatalf("call %d unexpectedly refused: %v", i, res.Error)
		}
		rc.Metadata["cost"] = "0.00001"
		rc.Response = &models.ChatCompletionResponse{}
		p.ProcessResponse(context.Background(), rc)
	}

	rc := makeRC("openai/gpt-4o-mini", "openrouter", map[string]string{
		"key_org_id":      "org-1",
		"auth_key_id":     "key_other",
		"auth_key_name":   "prefix-key",
		"auth_key_prefix": prefix,
	})
	if res := p.ProcessRequest(context.Background(), rc); res.Error == nil || res.Error.Status != 429 {
		t.Fatalf("4th call = %+v, want 429 refusal", res.Error)
	}
}

func TestOME1801_HardBudgetBoundedUnderConcurrentBurst(t *testing.T) {
	for _, burst := range []int{15, 30} {
		t.Run(fmt.Sprintf("burst_%d", burst), func(t *testing.T) {
			const keyID = "key_burst_test"
			store := testTenantStore("org-1", &tenant.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "daily",
				Keys: map[string]*tenant.BudgetLevelConfig{
					keyID: {
						Limit:  0.00006,
						Period: "daily",
						Action: tenant.BudgetActionBlock,
					},
				},
			})
			p := New(nil, testPricing(), false, store)

			start := make(chan struct{})
			var admitted atomic.Int32
			var refused atomic.Int32
			var admittedRCs sync.Map
			var wg sync.WaitGroup

			for i := 0; i < burst; i++ {
				wg.Add(1)
				go func(idx int) {
					defer wg.Done()
					<-start
					rc := makeRC("openai/gpt-4o-mini", "openrouter", map[string]string{
						"key_org_id":    "org-1",
						"auth_key_id":   keyID,
						"auth_key_name": "c7nea-burst",
					})
					res := p.ProcessRequest(context.Background(), rc)
					if res.Error != nil {
						if res.Error.Status != 429 {
							t.Errorf("call %d: status = %d, want 429", idx, res.Error.Status)
						}
						refused.Add(1)
						return
					}
					admitted.Add(1)
					admittedRCs.Store(idx, rc)
				}(i)
			}

			close(start)
			wg.Wait()

			gotAdmitted := int(admitted.Load())
			gotRefused := int(refused.Load())
			if gotAdmitted == 0 {
				t.Fatal("expected at least 1 call admitted")
			}
			// Must strictly bound concurrency: never admit the whole burst and
			// total worst-case spend at $0.00001/call must stay <= $0.00006.
			if gotAdmitted > 6 {
				t.Fatalf("burst %d: admitted %d concurrent calls (refused %d), overshoot exceeds $0.00006 hard budget", burst, gotAdmitted, gotRefused)
			}
			if gotAdmitted+gotRefused != burst {
				t.Fatalf("admitted(%d) + refused(%d) != burst(%d)", gotAdmitted, gotRefused, burst)
			}

			// Settle all admitted calls and verify holds are released cleanly.
			admittedRCs.Range(func(_, v any) bool {
				rc := v.(*models.RequestContext)
				rc.Metadata["cost"] = "0.00001"
				rc.Response = &models.ChatCompletionResponse{}
				p.ProcessResponse(context.Background(), rc)
				return true
			})

			hc := p.getOrgHierarchy("org-1")
			bc := hc.getOrCreateCounter("key", keyID)
			held, _ := bc.currentHeld("daily", p.clock())
			if held != 0 {
				t.Fatalf("heldSpend after settlement = %d, want 0", held)
			}
		})
	}
}

func TestOME1801_FinalizerReleasesHoldOnAbortedRequest(t *testing.T) {
	const keyID = "key_abort_test"
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "daily",
		Keys: map[string]*tenant.BudgetLevelConfig{
			keyID: {
				Limit:  0.00006,
				Period: "daily",
				Action: tenant.BudgetActionBlock,
			},
		},
	})
	p := New(nil, testPricing(), false, store)
	p.SetAdmissionEstimator(fixedEstimate(0.00006))

	rc1 := makeRC("openai/gpt-4o-mini", "openrouter", map[string]string{
		"key_org_id":    "org-1",
		"auth_key_id":   keyID,
		"auth_key_name": "abort-key",
	})
	if res := p.ProcessRequest(context.Background(), rc1); res.Error != nil {
		t.Fatalf("first call refused: %v", res.Error)
	}

	// Second concurrent call is blocked while rc1 holds the full budget.
	rc2 := makeRC("openai/gpt-4o-mini", "openrouter", map[string]string{
		"key_org_id":    "org-1",
		"auth_key_id":   keyID,
		"auth_key_name": "abort-key",
	})
	if res := p.ProcessRequest(context.Background(), rc2); res.Error == nil || res.Error.Status != 429 {
		t.Fatalf("concurrent call while rc1 in-flight = %+v, want 429", res.Error)
	}

	// Simulate aborted request (ProcessResponse never runs, only finalizers run).
	rc1.RunFinalizers()

	// Next call must now be admitted because rc1's hold was released.
	rc3 := makeRC("openai/gpt-4o-mini", "openrouter", map[string]string{
		"key_org_id":    "org-1",
		"auth_key_id":   keyID,
		"auth_key_name": "abort-key",
	})
	if res := p.ProcessRequest(context.Background(), rc3); res.Error != nil {
		t.Fatalf("call after finalizer release refused: %v", res.Error)
	}
}

type fakeSharedHoldBackend struct {
	mu    sync.Mutex
	spend map[string]float64
	holds map[string]map[string]float64
}

func newFakeSharedHoldBackend() *fakeSharedHoldBackend {
	return &fakeSharedHoldBackend{
		spend: make(map[string]float64),
		holds: make(map[string]map[string]float64),
	}
}

func (f *fakeSharedHoldBackend) bucket(org, level, key, period string) string {
	return org + "|" + level + "|" + key + "|" + period
}

func (f *fakeSharedHoldBackend) GetSpends(org string, levels []budgetpkg.SpendLevel) []budgetpkg.SpendReading {
	return readEach(f.GetSpend, org, levels)
}

func (f *fakeSharedHoldBackend) Available() bool { return true }

func (f *fakeSharedHoldBackend) RecordSpend(org, level, key, period, _ string, cost float64) (float64, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	b := f.bucket(org, level, key, period)
	f.spend[b] += cost
	return f.spend[b], true
}

func (f *fakeSharedHoldBackend) GetSpend(org, level, key, period string) (float64, map[string]float64, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	b := f.bucket(org, level, key, period)
	return f.spend[b], map[string]float64{}, true
}

func (f *fakeSharedHoldBackend) ReserveHold(org, level, key, period, _, holdID string, amount, limit, _ float64, _ time.Duration, admitLone bool, _ ...string) (float64, bool, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	b := f.bucket(org, level, key, period)
	spent, total := f.spend[b], f.spend[b]
	for _, v := range f.holds[b] {
		total += v
	}
	if limit > 0 && total+amount > limit && (!admitLone || total > spent || spent >= limit) {
		return total, false, true
	}
	if f.holds[b] == nil {
		f.holds[b] = make(map[string]float64)
	}
	f.holds[b][holdID] = amount
	return total + amount, true, true
}

func (f *fakeSharedHoldBackend) ReleaseHold(org, level, key, period, _, holdID string) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	b := f.bucket(org, level, key, period)
	delete(f.holds[b], holdID)
	return true
}

func TestOME1801_CrossReplicaRedisHoldBlocksConcurrentOvershoot(t *testing.T) {
	const keyID = "key_multi_replica"
	shared := newFakeSharedHoldBackend()
	makePlugin := func() *Plugin {
		store := testTenantStore("org-1", &tenant.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "daily",
			Keys: map[string]*tenant.BudgetLevelConfig{
				keyID: {
					Limit:  0.00005,
					Period: "daily",
					Action: tenant.BudgetActionBlock,
				},
			},
		})
		p := New(nil, testPricing(), false, store)
		p.SetRedisBudget(shared)
		p.SetAdmissionEstimator(fixedEstimate(0.00002))
		return p
	}

	p1 := makePlugin()
	p2 := makePlugin()

	var admitted atomic.Int32
	start := make(chan struct{})
	var wg sync.WaitGroup
	for i := 0; i < 10; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			<-start
			p := p1
			if idx%2 == 1 {
				p = p2
			}
			rc := makeRC("openai/gpt-4o-mini", "openrouter", map[string]string{
				"key_org_id":    "org-1",
				"auth_key_id":   keyID,
				"auth_key_name": "multi-rep",
			})
			if res := p.ProcessRequest(context.Background(), rc); res.Error == nil {
				admitted.Add(1)
			}
		}(i)
	}
	close(start)
	wg.Wait()

	// $0.00005 limit with $0.00002 hold -> at most 2 concurrent calls across both replicas.
	if got := admitted.Load(); got != 2 {
		t.Fatalf("cross-replica admitted = %d, want 2", got)
	}
}
