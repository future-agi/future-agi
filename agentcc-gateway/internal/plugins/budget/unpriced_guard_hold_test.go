package budget

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestUnpricedCallWithFullLimitGuardHoldDoesNotBookLimitAsSpend(t *testing.T) {
	store := testTenantStore("org-guard", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		OrgLimit:      100.0,
		OrgPeriod:     "monthly",
		HardLimit:     true,
		Action:        tenant.BudgetActionBlock,
	})
	p := New(nil, NewPricingLookup(nil), false, store)

	rc1 := makeRC("vendor/unpriced-model", "openrouter", map[string]string{
		"key_org_id":  "org-guard",
		"cost_source": string(models.CostSourceUnpriced),
	})
	if res := p.ProcessRequest(context.Background(), rc1); res.Error != nil {
		t.Fatalf("first unpriced call refused unexpectedly: %v", res.Error)
	}
	rc1.Response = &models.ChatCompletionResponse{
		Usage: &models.Usage{PromptTokens: 10, CompletionTokens: 5, TotalTokens: 15},
	}
	p.ProcessResponse(context.Background(), rc1)

	if rc1.Metadata["budget_unpriced_warning"] != "true" {
		t.Fatalf("expected budget_unpriced_warning=true, got %q", rc1.Metadata["budget_unpriced_warning"])
	}

	hc := p.getOrgHierarchy("org-guard")
	orgCounter := hc.getOrCreateCounter("org", "")
	orgCounter.mu.Lock()
	gotSpend := orgCounter.totalSpend
	gotHeld := orgCounter.heldSpend
	gotObservedMax := orgCounter.observedMax
	orgCounter.mu.Unlock()
	if gotSpend != 0 {
		t.Fatalf("org totalSpend = %v, want 0 (full-limit guard hold must not be booked as spend)", gotSpend)
	}
	if gotHeld != 0 {
		t.Fatalf("org heldSpend = %v, want 0 after release", gotHeld)
	}
	if gotObservedMax != 0 {
		t.Fatalf("org observedMax = %v, want 0 (guard hold must not seed observedMax)", gotObservedMax)
	}

	rc2 := makeRC("vendor/unpriced-model", "openrouter", map[string]string{
		"key_org_id":  "org-guard",
		"cost_source": string(models.CostSourceUnpriced),
	})
	if res := p.ProcessRequest(context.Background(), rc2); res.Error != nil {
		t.Fatalf("second call refused after unpriced guard-hold call: %v", res.Error)
	}
	p.ProcessResponse(context.Background(), rc2)
}

func TestUnpricedMultiLevelSettlesEachLevelFromOwnNonGuardHold(t *testing.T) {
	store := testTenantStore("org-multi", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		OrgLimit:      1000.0,
		OrgPeriod:     "monthly",
		HardLimit:     true,
		Action:        tenant.BudgetActionBlock,
		Keys: map[string]*tenant.BudgetLevelConfig{
			"key-a": {
				Limit:     5.0,
				Period:    "monthly",
				HardLimit: true,
				Action:    tenant.BudgetActionBlock,
			},
		},
	})
	p := New(nil, NewPricingLookup(nil), false, store)

	// Seed key-a with a prior observedMax of $0.50 while org has observedMax == 0
	// (so org places a $1000 limitGuard hold, while key-a places a $0.50 non-guard hold).
	hc := p.getOrgHierarchy("org-multi")
	keyCounter := hc.getOrCreateCounter("key", "key-a")
	p.recordToCounter(keyCounter, "gpt-4o", 0.50, "monthly", p.clock())

	rc := makeRC("vendor/unpriced-model", "openrouter", map[string]string{
		"key_org_id":  "org-multi",
		"key_name":    "key-a",
		"cost_source": string(models.CostSourceUnpriced),
	})
	if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
		t.Fatalf("unpriced multi-level call refused: %v", res.Error)
	}
	rc.Response = &models.ChatCompletionResponse{
		Usage: &models.Usage{PromptTokens: 10, CompletionTokens: 5, TotalTokens: 15},
	}
	p.ProcessResponse(context.Background(), rc)

	orgCounter := hc.getOrCreateCounter("org", "")
	orgCounter.mu.Lock()
	orgSpend := orgCounter.totalSpend
	orgObs := orgCounter.observedMax
	orgCounter.mu.Unlock()
	if orgSpend != 0 || orgObs != 0 {
		t.Fatalf("org level got spend=%v observedMax=%v, want 0/0 (must not book $1000 guard hold)", orgSpend, orgObs)
	}

	keyCounter.mu.Lock()
	keySpend := keyCounter.totalSpend
	keyObs := keyCounter.observedMax
	keyCounter.mu.Unlock()
	if keySpend != 1.0 {
		t.Fatalf("key-a totalSpend = %v, want 1.0 ($0.50 prior + $0.50 own non-guard hold, never $1000 org hold)", keySpend)
	}
	if keyObs != 0.50 {
		t.Fatalf("key-a observedMax = %v, want 0.50 unchanged", keyObs)
	}
}

func TestUnpricedCallWithGuardHoldAndSharedHoldBackendAllowsSubsequentCalls(t *testing.T) {
	store := testTenantStore("org-redis-guard", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		OrgLimit:      100.0,
		OrgPeriod:     "monthly",
		HardLimit:     true,
		Action:        tenant.BudgetActionBlock,
	})
	backend := newFakeSharedHoldBackend()
	p := New(nil, NewPricingLookup(nil), false, store)
	p.SetRedisBudget(backend)

	for i := 0; i < 3; i++ {
		rc := makeRC("vendor/unpriced-model", "openrouter", map[string]string{
			"key_org_id":  "org-redis-guard",
			"cost_source": string(models.CostSourceUnpriced),
		})
		if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
			t.Fatalf("call %d refused unexpectedly with shared hold backend: %v", i, res.Error)
		}
		rc.Response = &models.ChatCompletionResponse{
			Usage: &models.Usage{PromptTokens: 10, CompletionTokens: 5, TotalTokens: 15},
		}
		p.ProcessResponse(context.Background(), rc)
	}

	gotSpend, _, _ := backend.GetSpend("org-redis-guard", "org", "", "monthly")
	if gotSpend != 0 {
		t.Fatalf("shared backend spend = %v, want 0 for guard-hold unpriced calls", gotSpend)
	}
}
