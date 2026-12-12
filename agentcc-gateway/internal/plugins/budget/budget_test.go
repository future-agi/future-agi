package budget

import (
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"maps"
	"slices"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func boolPtr(b bool) *bool { return &b }

func testTracker() *budgetpkg.Tracker {
	return budgetpkg.NewTracker(config.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.8,
		Org: &config.BudgetLevelConfig{
			Limit: 10000.00,
			PerModel: map[string]float64{
				"gpt-4o": 3000.00,
			},
		},
		Teams: map[string]config.BudgetLevelConfig{
			"engineering": {
				Limit: 5000.00,
			},
			"marketing": {
				Limit: 1000.00,
				Hard:  boolPtr(false),
			},
		},
		Users: map[string]config.BudgetLevelConfig{
			"alice": {Limit: 500.00, Period: "daily"},
			"bob":   {Limit: 200.00},
		},
		Keys: map[string]config.BudgetLevelConfig{
			"ci-key": {Limit: 100.00, Period: "daily"},
		},
	})
}

func testPricing() *PricingLookup {
	return NewPricingLookup(nil)
}

func makeRC(model, provider string, metadata map[string]string) *models.RequestContext {
	rc := &models.RequestContext{
		Model:    model,
		Provider: provider,
		Metadata: make(map[string]string),
	}
	for k, v := range metadata {
		rc.Metadata[k] = v
	}
	return rc
}

func TestPlugin_Disabled(t *testing.T) {
	p := New(testTracker(), testPricing(), false, nil)
	rc := makeRC("gpt-4o", "openai", nil)
	result := p.ProcessRequest(context.Background(), rc)
	if result.Action != pipeline.Continue {
		t.Error("disabled plugin should continue")
	}
}

func TestPlugin_NilTracker(t *testing.T) {
	p := New(nil, testPricing(), true, nil)
	rc := makeRC("gpt-4o", "openai", nil)
	result := p.ProcessRequest(context.Background(), rc)
	if result.Action != pipeline.Continue {
		t.Error("nil tracker should continue")
	}
}

func TestPlugin_UnderBudget(t *testing.T) {
	p := New(testTracker(), testPricing(), true, nil)
	rc := makeRC("gpt-4o", "openai", map[string]string{
		"auth_key_owner": "alice",
		"key_team":       "engineering",
	})
	result := p.ProcessRequest(context.Background(), rc)
	if result.Error != nil {
		t.Fatalf("under budget should pass: %s", result.Error.Message)
	}
	if rc.Metadata["budget_remaining"] == "" {
		t.Error("budget_remaining should be set")
	}
}

func TestPlugin_HardCapBlocks(t *testing.T) {
	tracker := testTracker()
	p := New(tracker, testPricing(), true, nil)

	// Exhaust alice's daily budget.
	tracker.RecordSpend("", "alice", "", "gpt-4o", nil, 500.00)

	rc := makeRC("gpt-4o", "openai", map[string]string{
		"auth_key_owner": "alice",
	})
	result := p.ProcessRequest(context.Background(), rc)
	if result.Error == nil {
		t.Fatal("should be blocked by budget")
	}
	if result.Error.Status != 429 {
		t.Errorf("status = %d, want 429", result.Error.Status)
	}
	if result.Error.Code != "budget_exceeded" {
		t.Errorf("code = %q", result.Error.Code)
	}
	if rc.Metadata["budget_blocked_by"] == "" {
		t.Error("budget_blocked_by should be set")
	}
}

func TestPlugin_SoftCapWarns(t *testing.T) {
	tracker := testTracker()
	p := New(tracker, testPricing(), true, nil)

	// Exhaust marketing's soft budget.
	tracker.RecordSpend("marketing", "", "", "gpt-4o", nil, 1000.00)

	rc := makeRC("gpt-4o", "openai", map[string]string{
		"key_team": "marketing",
	})
	result := p.ProcessRequest(context.Background(), rc)
	if result.Error != nil {
		t.Fatalf("soft cap should not block: %s", result.Error.Message)
	}
	if rc.Metadata["budget_warning"] != "true" {
		t.Error("should have budget warning")
	}
}

func TestPlugin_TeamBudgetBlocks(t *testing.T) {
	tracker := testTracker()
	p := New(tracker, testPricing(), true, nil)

	tracker.RecordSpend("engineering", "", "", "gpt-3.5-turbo", nil, 5000.00)

	rc := makeRC("gpt-3.5-turbo", "openai", map[string]string{
		"key_team": "engineering",
	})
	result := p.ProcessRequest(context.Background(), rc)
	if result.Error == nil {
		t.Fatal("should be blocked by team budget")
	}
}

func TestPlugin_KeyBudgetBlocks(t *testing.T) {
	tracker := testTracker()
	p := New(tracker, testPricing(), true, nil)

	tracker.RecordSpend("", "", "ci-key", "gpt-4o", nil, 100.00)

	rc := makeRC("gpt-4o", "openai", map[string]string{
		"auth_key_name": "ci-key",
	})
	result := p.ProcessRequest(context.Background(), rc)
	if result.Error == nil {
		t.Fatal("should be blocked by key budget")
	}
}

func TestPlugin_OrgPerModelBudgetBlocks(t *testing.T) {
	tracker := testTracker()
	p := New(tracker, testPricing(), true, nil)

	tracker.RecordSpend("", "", "", "gpt-4o", nil, 3000.00)

	rc := makeRC("gpt-4o", "openai", map[string]string{})
	result := p.ProcessRequest(context.Background(), rc)
	if result.Error == nil {
		t.Fatal("should be blocked by org per-model budget")
	}
}

func TestPlugin_ProcessResponse_RecordsCost(t *testing.T) {
	tracker := testTracker()
	p := New(tracker, testPricing(), true, nil)

	rc := makeRC("gpt-4o", "openai", map[string]string{
		"auth_key_owner": "bob",
		"key_team":       "engineering",
	})
	rc.Response = &models.ChatCompletionResponse{
		Usage: &models.Usage{
			PromptTokens:     1000,
			CompletionTokens: 500,
		},
	}

	result := p.ProcessResponse(context.Background(), rc)
	if result.Action != pipeline.Continue {
		t.Error("ProcessResponse should continue")
	}

	// Cost should be tracked: 1000 * 2.50/1M + 500 * 10.00/1M = 0.0025 + 0.005 = 0.0075
	total, _ := tracker.GetSpend("team", "engineering")
	if total < 0.007 || total > 0.008 {
		t.Errorf("team spend = %f, want ~0.0075", total)
	}
}

func TestPlugin_ProcessResponse_FromCostMetadata(t *testing.T) {
	tracker := testTracker()
	p := New(tracker, testPricing(), true, nil)

	rc := makeRC("gpt-4o", "openai", map[string]string{
		"auth_key_owner": "alice",
		"cost":           "0.050000", // Pre-calculated by cost plugin
	})
	rc.Response = &models.ChatCompletionResponse{}

	p.ProcessResponse(context.Background(), rc)

	total, _ := tracker.GetSpend("user", "alice")
	if total < 0.049 || total > 0.051 {
		t.Errorf("user spend = %f, want ~0.05", total)
	}
}

func TestPlugin_ProcessResponse_NilResponse(t *testing.T) {
	tracker := testTracker()
	p := New(tracker, testPricing(), true, nil)

	rc := makeRC("gpt-4o", "openai", map[string]string{
		"auth_key_owner": "alice",
	})
	// No response, no cost metadata.
	result := p.ProcessResponse(context.Background(), rc)
	if result.Action != pipeline.Continue {
		t.Error("should continue with nil response")
	}
}

func TestPlugin_ProcessResponse_BudgetRemainingUpdated(t *testing.T) {
	tracker := testTracker()
	p := New(tracker, testPricing(), true, nil)

	rc := makeRC("gpt-4o", "openai", map[string]string{
		"auth_key_owner": "alice",
		"cost":           "100.00",
	})
	rc.Response = &models.ChatCompletionResponse{}

	p.ProcessResponse(context.Background(), rc)

	if rc.Metadata["budget_remaining"] == "" {
		t.Error("budget_remaining should be set after ProcessResponse")
	}
}

func TestPlugin_NameAndPriority(t *testing.T) {
	p := New(testTracker(), testPricing(), true, nil)
	if p.Name() != "budget" {
		t.Errorf("name = %q", p.Name())
	}
	if p.Priority() != 40 {
		t.Errorf("priority = %d", p.Priority())
	}
}

func TestPlugin_ExtractTags(t *testing.T) {
	rc := makeRC("gpt-4o", "openai", map[string]string{
		"tag:project":    "alpha",
		"tag:department": "research",
		"auth_key_owner": "alice",
	})
	tags := extractTags(rc)
	if tags["project"] != "alpha" {
		t.Errorf("project tag = %q", tags["project"])
	}
	if tags["department"] != "research" {
		t.Errorf("department tag = %q", tags["department"])
	}
	if _, ok := tags["auth_key_owner"]; ok {
		t.Error("non-tag metadata should not be in tags")
	}
}

func TestPlugin_RbacTeamFallback(t *testing.T) {
	tracker := testTracker()
	p := New(tracker, testPricing(), true, nil)

	// Use rbac_team instead of key_team.
	tracker.RecordSpend("engineering", "", "", "gpt-4o", nil, 5000.00)

	rc := makeRC("gpt-4o", "openai", map[string]string{
		"rbac_team": "engineering",
	})
	result := p.ProcessRequest(context.Background(), rc)
	if result.Error == nil {
		t.Fatal("should be blocked via rbac_team fallback")
	}
}

// --- Per-org hierarchical budget tests ---

func testTenantStore(orgID string, budgets *tenant.BudgetsConfig) *tenant.Store {
	store := tenant.NewStore()
	store.Set(orgID, &tenant.OrgConfig{
		Budgets: budgets,
	})
	return store
}

func TestPerOrg_OrgLevelBlocks(t *testing.T) {
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.8,
		OrgLimit:      100.0,
		HardLimit:     true,
	})
	p := New(nil, testPricing(), false, store)

	// Record spend to exhaust org budget.
	rc := makeRC("gpt-4o", "openai", map[string]string{
		"key_org_id": "org-1",
		"cost":       "100.00",
	})
	rc.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), rc)

	// Next request should be blocked.
	rc2 := makeRC("gpt-4o", "openai", map[string]string{
		"key_org_id": "org-1",
	})
	result := p.ProcessRequest(context.Background(), rc2)
	if result.Error == nil {
		t.Fatal("should be blocked by per-org budget")
	}
	if result.Error.Code != "org_budget_exceeded" {
		t.Errorf("code = %q, want org_budget_exceeded", result.Error.Code)
	}
}

func TestPerOrg_TeamLevelBlocks(t *testing.T) {
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.8,
		Teams: map[string]*tenant.BudgetLevelConfig{
			"engineering": {Limit: 50.0},
		},
	})
	p := New(nil, testPricing(), false, store)

	// Record team spend.
	rc := makeRC("gpt-4o", "openai", map[string]string{
		"key_org_id":     "org-1",
		"key_team":       "engineering",
		"cost":           "50.00",
	})
	rc.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), rc)

	// Next request for same team should be blocked.
	rc2 := makeRC("gpt-4o", "openai", map[string]string{
		"key_org_id": "org-1",
		"key_team":   "engineering",
	})
	result := p.ProcessRequest(context.Background(), rc2)
	if result.Error == nil {
		t.Fatal("should be blocked by per-org team budget")
	}
	if result.Error.Code != "org_budget_exceeded" {
		t.Errorf("code = %q", result.Error.Code)
	}
}

func TestPerOrg_UserLevelBlocks(t *testing.T) {
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "daily",
		WarnThreshold: 0.8,
		Users: map[string]*tenant.BudgetLevelConfig{
			"alice": {Limit: 25.0, Period: "daily"},
		},
	})
	p := New(nil, testPricing(), false, store)

	rc := makeRC("gpt-4o", "openai", map[string]string{
		"key_org_id":     "org-1",
		"auth_key_owner": "alice",
		"cost":           "25.00",
	})
	rc.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), rc)

	rc2 := makeRC("gpt-4o", "openai", map[string]string{
		"key_org_id":     "org-1",
		"auth_key_owner": "alice",
	})
	result := p.ProcessRequest(context.Background(), rc2)
	if result.Error == nil {
		t.Fatal("should be blocked by per-org user budget")
	}
}

func TestPerOrg_KeyLevelBlocks(t *testing.T) {
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.8,
		Keys: map[string]*tenant.BudgetLevelConfig{
			"ci-key": {Limit: 10.0, Period: "daily"},
		},
	})
	p := New(nil, testPricing(), false, store)

	rc := makeRC("gpt-4o", "openai", map[string]string{
		"key_org_id":    "org-1",
		"auth_key_name": "ci-key",
		"cost":          "10.00",
	})
	rc.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), rc)

	rc2 := makeRC("gpt-4o", "openai", map[string]string{
		"key_org_id":    "org-1",
		"auth_key_name": "ci-key",
	})
	result := p.ProcessRequest(context.Background(), rc2)
	if result.Error == nil {
		t.Fatal("should be blocked by per-org key budget")
	}
}

type keySeedRecorder struct {
	scopeRecorder
	seeds map[[4]string]float64
	times map[[4]string]time.Time
}

func newKeySeedRecorder() *keySeedRecorder {
	return &keySeedRecorder{seeds: make(map[[4]string]float64), times: make(map[[4]string]time.Time)}
}

func (r *keySeedRecorder) SeedSpendFloorAt(org, level, key, period string, at time.Time, spend float64, _ map[string]float64) bool {
	scope := [4]string{org, level, key, period}
	r.seeds[scope] = spend
	r.times[scope] = at
	return true
}

func TestPerOrg_RestartRestoresNamedKeyBudgets(t *testing.T) {
	const orgID = "org-1"
	store := testTenantStore(orgID, &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "daily",
		Keys: map[string]*tenant.BudgetLevelConfig{
			"build-service": {Limit: 15.75, Period: "monthly"},
			"batch-service": {Limit: 25, Period: "monthly"},
			"daily-service": {Limit: 10},
		},
	})
	p := New(nil, testPricing(), true, store)
	ledger := newKeySeedRecorder()
	p.SetRedisBudget(ledger)
	restore := p.NewStartupRestore()
	restore.ConfigChanged(orgID)
	restore.Restore(&tenant.SpendSummary{
		Period:      "monthly",
		PeriodStart: budgetpkg.PeriodStart("monthly", time.Now().UTC()).Format(time.RFC3339),
		Orgs: map[string]tenant.OrgSpendSummary{
			orgID: {PerKey: map[string]float64{"build-service": 15.75, "batch-service": 24.25, "daily-service": 100}},
		},
	})
	wantSeeds := map[[4]string]float64{
		{orgID, "key", "build-service", "monthly"}: 15.75,
		{orgID, "key", "batch-service", "monthly"}: 24.25,
	}
	if !maps.Equal(ledger.seeds, wantSeeds) {
		t.Errorf("Redis seeds = %v, want %v", ledger.seeds, wantSeeds)
	}
	p.SetRedisBudget(nil) // Check the independently seeded in-memory counters.

	request := func(id, name string) *models.RequestContext {
		return makeRC("test-model", "test-provider", map[string]string{
			tenant.MetadataKeyOrgID: orgID,
			"auth_key_id":           id,
			"auth_key_name":         name,
		})
	}
	result := p.ProcessRequest(context.Background(), request("key-1", "build-service"))
	if result.Error == nil || result.Error.Status != 429 || result.Error.Code != "org_budget_exceeded" {
		t.Fatalf("exhausted key: got %v, want a budget rejection", result.Error)
	}
	rc := request("key-2", "batch-service")
	if result := p.ProcessRequest(context.Background(), rc); result.Action != pipeline.Continue {
		t.Fatalf("under-budget key: got %v, want continue", result)
	}
	if remaining := rc.Metadata["org_budget_remaining"]; remaining != "0.75" {
		t.Errorf("under-budget key: got %q remaining, want 0.75", remaining)
	}
	rc = request("key-3", "daily-service")
	if result := p.ProcessRequest(context.Background(), rc); result.Action != pipeline.Continue {
		t.Fatalf("daily key: got %v, want continue", result)
	}
	if remaining := rc.Metadata["org_budget_remaining"]; remaining != "10.00" {
		t.Errorf("daily key: got %q remaining, want full budget of 10.00", remaining)
	}
}

func TestPerOrg_RestartSummaryBeforeConfig(t *testing.T) {
	for _, tc := range []struct {
		name     string
		rollover bool
	}{
		{"same month", false},
		{"next month", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				const orgID, key = "org-1", "build-service"
				store := tenant.NewStore()
				p := New(nil, testPricing(), true, store)
				ledger := newKeySeedRecorder()
				p.SetRedisBudget(ledger)
				restore := p.NewStartupRestore()
				store.SetOnChange(func(id string) {
					p.InvalidateOrg(id)
					restore.ConfigChanged(id)
				})

				start := budgetpkg.PeriodStart("monthly", time.Now().UTC())
				midnight := start.AddDate(0, 1, 0)
				time.Sleep(time.Until(midnight.Add(-time.Second)))
				restore.Restore(&tenant.SpendSummary{
					Period:      "monthly",
					PeriodStart: start.Format(time.RFC3339),
					Orgs:        map[string]tenant.OrgSpendSummary{orgID: {PerKey: map[string]float64{key: 8}}},
				})
				if len(ledger.seeds) != 0 {
					t.Fatal("seeded before loading org config")
				}
				if tc.rollover {
					time.Sleep(time.Until(midnight))
				}
				budgets := &tenant.BudgetsConfig{
					Enabled: true,
					Keys:    map[string]*tenant.BudgetLevelConfig{key: {Limit: 10, Period: "monthly"}},
				}
				store.MergeBulk(map[string]*tenant.OrgConfig{orgID: {Budgets: budgets}}, map[string]struct{}{orgID: {}})

				want := map[[4]string]float64{}
				remaining := "10.00"
				if !tc.rollover {
					want[[4]string{orgID, "key", key, "monthly"}] = 8
					remaining = "2.00"
				}
				if !maps.Equal(ledger.seeds, want) {
					t.Errorf("Redis seeds = %v, want %v", ledger.seeds, want)
				}
				clear(ledger.seeds)
				restore.ConfigChanged(orgID)
				if len(ledger.seeds) != 0 {
					t.Error("a later config notification replayed the snapshot")
				}
				p.SetRedisBudget(nil)
				rc := makeRC("test-model", "test-provider", map[string]string{
					tenant.MetadataKeyOrgID: orgID, "auth_key_name": key,
				})
				if result := p.ProcessRequest(context.Background(), rc); result.Action != pipeline.Continue {
					t.Fatalf("under-budget key: got %v, want continue", result)
				}
				if got := rc.Metadata["org_budget_remaining"]; got != remaining {
					t.Errorf("local balance = %q, want %q", got, remaining)
				}
			})
		})
	}
}

func TestPerOrg_RestoreSurvivesIdenticalRefresh(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const orgID = "org-1"
		store := tenant.NewStore()
		refresh := func() {
			t.Helper()
			const raw = `{"budgets":{"enabled":true,"default_period":"daily","org_limit":50,
				"users":{"alice":{"limit":10}},"keys":{"build-service":{"limit":10,"period":"daily"}}}}`
			var cfg tenant.OrgConfig
			if err := json.Unmarshal([]byte(raw), &cfg); err != nil {
				t.Fatal(err)
			}
			store.MergeBulk(map[string]*tenant.OrgConfig{orgID: &cfg}, map[string]struct{}{orgID: {}})
		}
		refresh()
		p := New(nil, nil, false, store)
		ledger := newKeySeedRecorder()
		p.SetRedisBudget(ledger)
		restore := p.NewStartupRestore()
		now := time.Now().UTC()
		restore.Restore(&tenant.SpendSummary{
			Period:      "daily",
			PeriodStart: budgetpkg.PeriodStart("daily", now).Format(time.RFC3339),
			Orgs: map[string]tenant.OrgSpendSummary{orgID: {
				TotalSpend: 8, PerUser: map[string]float64{"alice": 6}, PerKey: map[string]float64{"build-service": 4},
			}},
		})
		seed := restore.claim(orgID)
		if seed == nil {
			t.Fatal("did not claim current daily snapshot")
		}
		store.SetOnChange(func(string) { t.Fatal("identical refresh fired a change callback") })
		refresh()
		seed()

		want := map[[4]string]float64{
			{orgID, "org", "", "daily"}:              8,
			{orgID, "user", "alice", "daily"}:        6,
			{orgID, "key", "build-service", "daily"}: 4,
		}
		if !maps.Equal(ledger.seeds, want) {
			t.Errorf("Redis seeds = %v, want %v", ledger.seeds, want)
		}
		hc := p.getOrgHierarchy(orgID)
		for scope, spend := range want {
			bc := hc.getOrCreateCounter(scope[1], scope[2])
			if got, _ := p.getCounterSpend(bc, scope[3], now); got != spend {
				t.Errorf("local spend for %v = %v, want %v", scope, got, spend)
			}
		}
	})
}

func TestPerOrg_RestoreSkipsReplacedConfig(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const orgID = "org-1"
		store := testTenantStore(orgID, &tenant.BudgetsConfig{Enabled: true, OrgLimit: 50, OrgPeriod: "daily"})
		p := New(nil, nil, false, store)
		ledger := newKeySeedRecorder()
		p.SetRedisBudget(ledger)
		restore := p.NewStartupRestore()
		now := time.Now().UTC()
		restore.Restore(&tenant.SpendSummary{
			Period:      "daily",
			PeriodStart: budgetpkg.PeriodStart("daily", now).Format(time.RFC3339),
			Orgs:        map[string]tenant.OrgSpendSummary{orgID: {TotalSpend: 8}},
		})
		seed := restore.claim(orgID)
		if seed == nil {
			t.Fatal("did not claim current daily snapshot")
		}
		store.SetOnChange(func(id string) {
			p.InvalidateOrg(id)
			restore.ConfigChanged(id)
		})
		store.MergeBulk(map[string]*tenant.OrgConfig{orgID: {
			Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 50, OrgPeriod: "monthly"},
		}}, map[string]struct{}{orgID: {}})
		seed()

		bc := p.getOrgHierarchy(orgID).getOrCreateCounter("org", "")
		if got, _ := p.getCounterSpend(bc, "monthly", now); got != 0 {
			t.Errorf("replacement monthly counter = %v, want 0", got)
		}
		if len(ledger.seeds) != 0 {
			t.Errorf("Redis seeded from replaced config: %v", ledger.seeds)
		}
	})
}

func TestPerOrg_SummaryBetweenInvalidationAndConfigChanged(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const orgID = "org-1"
		store := tenant.NewStore()
		p := New(nil, testPricing(), true, store) // no Redis
		restore := p.NewStartupRestore()
		checkOrgRemaining := func(want string) {
			t.Helper()
			rc := makeRC("model", "provider", map[string]string{tenant.MetadataKeyOrgID: orgID})
			if result := p.ProcessRequest(context.Background(), rc); result.Action != pipeline.Continue {
				t.Fatalf("under-budget org: got %v, want continue", result)
			}
			if got := rc.Metadata["org_budget_remaining"]; got != want {
				t.Fatalf("org remaining = %q, want %q", got, want)
			}
		}
		store.SetOnChange(func(id string) {
			// MergeBulk has published the first config. Model a response before
			// the gateway's invalidation callback runs; its local charge is lost.
			rc := makeRC("model", "provider", map[string]string{tenant.MetadataKeyOrgID: id, "cost": "11"})
			p.ProcessResponse(context.Background(), rc)
			checkOrgRemaining("39.00")
			p.InvalidateOrg(id)
			restore.Restore(&tenant.SpendSummary{
				Period:      "monthly",
				PeriodStart: budgetpkg.PeriodStart("monthly", time.Now().UTC()).Format(time.RFC3339),
				Orgs: map[string]tenant.OrgSpendSummary{
					id: {TotalSpend: 8, PerUser: map[string]float64{"alice": 8}},
				},
			})
			checkOrgRemaining("50.00") // not claimed until the callback signals readiness
			restore.ConfigChanged(id)
		})
		budgets := &tenant.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "monthly",
			OrgLimit:      50,
			HardLimit:     true,
			Users:         map[string]*tenant.BudgetLevelConfig{"alice": {Limit: 8}},
		}
		store.MergeBulk(map[string]*tenant.OrgConfig{orgID: {Budgets: budgets}}, map[string]struct{}{orgID: {}})
		checkOrgRemaining("42.00") // snapshot of 8, not the discarded live balance of 11
		rc := makeRC("model", "provider", map[string]string{
			tenant.MetadataKeyOrgID: orgID, "auth_key_owner": "alice",
		})
		result := p.ProcessRequest(context.Background(), rc)
		if result.Error == nil || result.Error.Status != 429 || result.Error.Code != "org_budget_exceeded" {
			t.Fatalf("exhausted monthly user: got %v, want a budget rejection", result.Error)
		}
	})
}

func TestPerOrg_SummaryFirstRestoresMonthlyOrgAndKeyButNotDailyUser(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const orgID = "org-1"
		store := tenant.NewStore()
		p := New(nil, testPricing(), true, store) // no Redis
		restore := p.NewStartupRestore()
		store.SetOnChange(restore.ConfigChanged)
		restore.Restore(&tenant.SpendSummary{
			Period:      "monthly",
			PeriodStart: budgetpkg.PeriodStart("monthly", time.Now().UTC()).Format(time.RFC3339),
			Orgs: map[string]tenant.OrgSpendSummary{
				orgID: {
					TotalSpend: 100,
					PerUser:    map[string]float64{"alice": 100},
					PerKey:     map[string]float64{"build-service": 8},
				},
			},
		})
		budgets := &tenant.BudgetsConfig{
			Enabled:   true,
			OrgLimit:  150,
			HardLimit: true,
			Users:     map[string]*tenant.BudgetLevelConfig{"alice": {Limit: 10, Period: "daily"}},
			Keys:      map[string]*tenant.BudgetLevelConfig{"build-service": {Limit: 10, Period: "monthly"}},
		}
		store.MergeBulk(map[string]*tenant.OrgConfig{orgID: {Budgets: budgets}}, map[string]struct{}{orgID: {}})
		rc := makeRC("model", "provider", map[string]string{tenant.MetadataKeyOrgID: orgID})
		if result := p.ProcessRequest(context.Background(), rc); result.Action != pipeline.Continue {
			t.Fatalf("under-budget monthly org: got %v, want continue", result)
		}
		if got := rc.Metadata["org_budget_remaining"]; got != "50.00" {
			t.Errorf("monthly org remaining = %q, want 50.00 after replay", got)
		}
		rc = makeRC("model", "provider", map[string]string{
			tenant.MetadataKeyOrgID: orgID, "auth_key_owner": "alice",
		})
		if result := p.ProcessRequest(context.Background(), rc); result.Action != pipeline.Continue {
			t.Fatalf("monthly replay blocked a request: %v", result)
		}
		if got := rc.Metadata["org_budget_remaining"]; got != "10.00" {
			t.Errorf("daily user remaining = %q, want 10.00", got)
		}
		rc = makeRC("model", "provider", map[string]string{
			tenant.MetadataKeyOrgID: orgID, "auth_key_name": "build-service",
		})
		if result := p.ProcessRequest(context.Background(), rc); result.Action != pipeline.Continue {
			t.Fatalf("under-budget monthly key: got %v, want continue", result)
		}
		if got := rc.Metadata["org_budget_remaining"]; got != "2.00" {
			t.Errorf("monthly key remaining = %q, want 2.00 after replay", got)
		}
	})
}

func TestPerOrg_RestartOrgAndUserWindows(t *testing.T) {
	const orgID = "org-1"
	for _, order := range []string{"config-first", "summary-first"} {
		for _, tc := range []struct {
			name, orgPeriod, userPeriod string
			monthOffset                 int
			orgRemaining, userRemaining string
			seeds                       map[[4]string]float64
		}{
			{"monthly org, daily user", "", "daily", 0, "25.00", "10.00", map[[4]string]float64{{orgID, "org", "", "monthly"}: 25}},
			{"daily org, monthly user", "daily", "", 0, "50.00", "4.00", map[[4]string]float64{{orgID, "user", "alice", "monthly"}: 6}},
			{"previous month", "", "", -1, "50.00", "10.00", nil},
		} {
			t.Run(order+"/"+tc.name, func(t *testing.T) {
				synctest.Test(t, func(t *testing.T) {
					store := tenant.NewStore()
					p := New(nil, testPricing(), true, store)
					ledger := newKeySeedRecorder()
					p.SetRedisBudget(ledger)
					restore := p.NewStartupRestore()
					store.SetOnChange(func(id string) {
						p.InvalidateOrg(id)
						restore.ConfigChanged(id)
					})
					budgets := &tenant.BudgetsConfig{
						Enabled:       true,
						DefaultPeriod: "monthly",
						OrgPeriod:     tc.orgPeriod,
						OrgLimit:      50,
						HardLimit:     true,
						Users:         map[string]*tenant.BudgetLevelConfig{"alice": {Limit: 10, Period: tc.userPeriod}},
					}
					loadConfig := func() {
						store.MergeBulk(map[string]*tenant.OrgConfig{orgID: {Budgets: budgets}}, map[string]struct{}{orgID: {}})
					}
					if order == "config-first" {
						loadConfig()
					}
					start := budgetpkg.PeriodStart("monthly", time.Now().UTC()).AddDate(0, tc.monthOffset, 0)
					restore.Restore(&tenant.SpendSummary{
						Period:      "monthly",
						PeriodStart: start.Format(time.RFC3339),
						Orgs:        map[string]tenant.OrgSpendSummary{orgID: {TotalSpend: 25, PerUser: map[string]float64{"alice": 6}}},
					})
					if order == "summary-first" {
						if len(ledger.seeds) != 0 {
							t.Fatal("Redis seeded before tenant config was available")
						}
						loadConfig()
					}
					if !maps.Equal(ledger.seeds, tc.seeds) {
						t.Errorf("Redis seeds = %v, want %v", ledger.seeds, tc.seeds)
					}
					p.SetRedisBudget(nil)
					for user, want := range map[string]string{"": tc.orgRemaining, "alice": tc.userRemaining} {
						rc := makeRC("model", "provider", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_owner": user})
						if result := p.ProcessRequest(context.Background(), rc); result.Action != pipeline.Continue {
							t.Fatalf("user %q: got %v, want continue", user, result)
						}
						if got := rc.Metadata["org_budget_remaining"]; got != want {
							t.Errorf("user %q: remaining = %q, want %q", user, got, want)
						}
					}
				})
			})
		}
	}
}

func TestPerOrg_RedisSeedsUseAcceptedWindow(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const orgID = "org-1"
		store := testTenantStore(orgID, &tenant.BudgetsConfig{
			Enabled:  true,
			OrgLimit: 50,
			Users:    map[string]*tenant.BudgetLevelConfig{"alice": {Limit: 10}},
			Keys:     map[string]*tenant.BudgetLevelConfig{"build-service": {Limit: 10}},
		})
		p := New(nil, nil, false, store)
		ledger := newKeySeedRecorder()
		p.SetRedisBudget(ledger)
		restore := p.NewStartupRestore()
		start := budgetpkg.PeriodStart("monthly", time.Now().UTC())
		midnight := start.AddDate(0, 1, 0)
		time.Sleep(time.Until(midnight.Add(-time.Second)))
		accepted := time.Now().UTC()
		restore.Restore(&tenant.SpendSummary{
			Period:      "monthly",
			PeriodStart: start.Format(time.RFC3339),
			Orgs: map[string]tenant.OrgSpendSummary{orgID: {
				TotalSpend: 8, PerUser: map[string]float64{"alice": 6}, PerKey: map[string]float64{"build-service": 4},
			}},
		})
		seed := restore.claim(orgID)
		if seed == nil {
			t.Fatal("did not claim current monthly snapshot")
		}
		time.Sleep(time.Until(midnight))
		seed()

		for level, key := range map[string]string{"org": "", "user": "alice", "key": "build-service"} {
			if got := ledger.times[[4]string{orgID, level, key, "monthly"}]; !got.Equal(accepted) {
				t.Errorf("%s Redis seed time = %v, want %v", level, got, accepted)
			}
		}
	})
}

func TestPerOrg_LocalSnapshotFloor(t *testing.T) {
	for _, tc := range []struct {
		name                  string
		live, want, wantModel float64
		rollover              bool
	}{
		{"smaller live balance", 2, 8, 4, false},
		{"larger live balance", 11, 11, 11, false},
		{"larger balance in previous window", 11, 8, 4, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				const orgID = "org-1"
				budgets := &tenant.BudgetsConfig{
					Enabled:  true,
					OrgLimit: 50,
					Users:    map[string]*tenant.BudgetLevelConfig{"alice": {Limit: 10}},
					Keys:     map[string]*tenant.BudgetLevelConfig{"build-service": {Limit: 10}},
				}
				p := New(nil, testPricing(), true, testTenantStore(orgID, budgets))
				restore := p.NewStartupRestore()
				restore.ConfigChanged(orgID)
				rc := makeRC("live", "provider", map[string]string{
					tenant.MetadataKeyOrgID: orgID, "auth_key_owner": "alice", "auth_key_name": "build-service",
				})
				p.recordOrgHierarchicalSpend(budgets, orgID, rc, tc.live)
				if tc.rollover {
					start := budgetpkg.PeriodStart("monthly", time.Now().UTC())
					time.Sleep(time.Until(start.AddDate(0, 1, 0)))
				}
				now := time.Now().UTC()
				restore.Restore(&tenant.SpendSummary{
					Period:      "monthly",
					PeriodStart: budgetpkg.PeriodStart("monthly", now).Format(time.RFC3339),
					Orgs: map[string]tenant.OrgSpendSummary{orgID: {
						TotalSpend: 8,
						PerModel:   map[string]float64{"live": 4, "snapshot-only": 4},
						PerUser:    map[string]float64{"alice": 8},
						PerKey:     map[string]float64{"build-service": 8},
					}},
				})
				for level, key := range map[string]string{"org": "", "user": "alice", "key": "build-service"} {
					bc := p.getOrgHierarchy(orgID).getOrCreateCounter(level, key)
					got, models := p.getCounterSpend(bc, "monthly", now)
					if got != tc.want {
						t.Errorf("%s spend = %v, want %v", level, got, tc.want)
					}
					var wantModels map[string]float64
					if level == "org" {
						wantModels = map[string]float64{"live": tc.wantModel, "snapshot-only": 4}
					} else if !tc.rollover {
						wantModels = map[string]float64{"live": tc.live}
					}
					if !maps.Equal(models, wantModels) {
						t.Errorf("%s model spend = %v, want %v", level, models, wantModels)
					}
				}
			})
		})
	}
}

func TestPerOrg_TagLevelBlocks(t *testing.T) {
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.8,
		Tags: map[string]*tenant.BudgetLevelConfig{
			"project:alpha": {Limit: 20.0},
		},
	})
	p := New(nil, testPricing(), false, store)

	rc := makeRC("gpt-4o", "openai", map[string]string{
		"key_org_id":   "org-1",
		"tag:project":  "alpha",
		"cost":         "20.00",
	})
	rc.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), rc)

	rc2 := makeRC("gpt-4o", "openai", map[string]string{
		"key_org_id":  "org-1",
		"tag:project": "alpha",
	})
	result := p.ProcessRequest(context.Background(), rc2)
	if result.Error == nil {
		t.Fatal("should be blocked by per-org tag budget")
	}
}

func TestPerOrg_SoftCapWarns(t *testing.T) {
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.8,
		Teams: map[string]*tenant.BudgetLevelConfig{
			"marketing": {Limit: 100.0, Hard: boolPtr(false)},
		},
	})
	p := New(nil, testPricing(), false, store)

	rc := makeRC("gpt-4o", "openai", map[string]string{
		"key_org_id": "org-1",
		"key_team":   "marketing",
		"cost":       "100.00",
	})
	rc.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), rc)

	rc2 := makeRC("gpt-4o", "openai", map[string]string{
		"key_org_id": "org-1",
		"key_team":   "marketing",
	})
	result := p.ProcessRequest(context.Background(), rc2)
	if result.Error != nil {
		t.Fatalf("soft cap should not block: %s", result.Error.Message)
	}
	if rc2.Metadata["org_budget_warning"] != "true" {
		t.Error("should have org_budget_warning")
	}
}

func TestPerOrg_PerModelBlocks(t *testing.T) {
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.8,
		Teams: map[string]*tenant.BudgetLevelConfig{
			"engineering": {
				Limit: 1000.0,
				PerModel: map[string]float64{
					"gpt-4o": 50.0,
				},
			},
		},
	})
	p := New(nil, testPricing(), false, store)

	rc := makeRC("gpt-4o", "openai", map[string]string{
		"key_org_id": "org-1",
		"key_team":   "engineering",
		"cost":       "50.00",
	})
	rc.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), rc)

	rc2 := makeRC("gpt-4o", "openai", map[string]string{
		"key_org_id": "org-1",
		"key_team":   "engineering",
	})
	result := p.ProcessRequest(context.Background(), rc2)
	if result.Error == nil {
		t.Fatal("should be blocked by per-org per-model budget")
	}
}

func TestPerOrg_UnknownTeamPasses(t *testing.T) {
	store := testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "monthly",
		WarnThreshold: 0.8,
		Teams: map[string]*tenant.BudgetLevelConfig{
			"engineering": {Limit: 50.0},
		},
	})
	p := New(nil, testPricing(), false, store)

	// Unknown team should not be budget-checked.
	rc := makeRC("gpt-4o", "openai", map[string]string{
		"key_org_id": "org-1",
		"key_team":   "sales",
	})
	result := p.ProcessRequest(context.Background(), rc)
	if result.Error != nil {
		t.Fatalf("unknown team should not be blocked: %s", result.Error.Message)
	}
}

// ---------------------------------------------------------------------------
// Unpriced models (#3445): a budget that cannot price a request must say so
// ---------------------------------------------------------------------------

func rcWithUsage(model string, prompt, completion int) *models.RequestContext {
	rc := makeRC(model, "anthropic", nil)
	rc.Response = &models.ChatCompletionResponse{
		Usage: &models.Usage{PromptTokens: prompt, CompletionTokens: completion, TotalTokens: prompt + completion},
	}
	return rc
}

func captureSlog(t *testing.T) *bytes.Buffer {
	t.Helper()
	var buf bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return &buf
}

func TestProcessResponse_UnpricedModel_WarnsOncePerModel(t *testing.T) {
	buf := captureSlog(t)
	p := New(testTracker(), testPricing(), true, nil)

	for i := 0; i < 5; i++ {
		p.ProcessResponse(context.Background(), rcWithUsage("glm-5.3-flash", 1000, 500))
	}
	p.ProcessResponse(context.Background(), rcWithUsage("another-unpriced-model", 10, 10))
	p.ProcessResponse(context.Background(), rcWithUsage("gpt-4o", 1000, 500)) // priced: no warning

	out := buf.String()
	if n := strings.Count(out, "model=glm-5.3-flash"); n != 1 {
		t.Errorf("warned %d times for glm-5.3-flash, want exactly 1\n%s", n, out)
	}
	if n := strings.Count(out, "model=another-unpriced-model"); n != 1 {
		t.Errorf("warned %d times for another-unpriced-model, want exactly 1\n%s", n, out)
	}
	if strings.Contains(out, "model=gpt-4o") {
		t.Errorf("priced model must not warn\n%s", out)
	}
	if !strings.Contains(out, "cost_tracking.custom_pricing") {
		t.Errorf("warning should tell the operator how to fix it\n%s", out)
	}
}

func TestProcessResponse_UnpricedModel_NoWarningWhenNothingToPrice(t *testing.T) {
	buf := captureSlog(t)

	// Zero tokens: nothing was consumed, so nothing went unmetered.
	New(testTracker(), testPricing(), true, nil).
		ProcessResponse(context.Background(), rcWithUsage("glm-5.3-flash", 0, 0))
	// Budgets off: a missing price costs the operator nothing.
	New(testTracker(), testPricing(), false, nil).
		ProcessResponse(context.Background(), rcWithUsage("glm-5.3-flash", 1000, 500))

	if out := buf.String(); strings.Contains(out, "no pricing for model") {
		t.Fatalf("unexpected warning:\n%s", out)
	}
}

func TestProcessResponse_CustomPricedModel_NoWarningAndMetered(t *testing.T) {
	buf := captureSlog(t)
	tracker := testTracker()
	pricing := NewPricingLookup(map[string]config.CustomPricing{
		"glm-5.3-flash": {InputPerMTok: 1.00, OutputPerMTok: 2.00},
	})
	p := New(tracker, pricing, true, nil)

	p.ProcessResponse(context.Background(), rcWithUsage("glm-5.3-flash", 1000, 500))

	if out := buf.String(); strings.Contains(out, "no pricing for model") {
		t.Fatalf("a model with custom_pricing must not warn:\n%s", out)
	}
	// 1000*$1/1M + 500*$2/1M = $0.002
	if total, _ := tracker.GetSpend("org", ""); total < 0.0019 || total > 0.0021 {
		t.Fatalf("org spend = %v, want ~0.002", total)
	}
}

// The budget table and the model database are separate: an operator who sets
// only the budget's price still logs the request without a cost, so the hint
// has to name both keys.
func TestProcessResponse_UnpricedModel_HintNamesBothPricingKeys(t *testing.T) {
	buf := captureSlog(t)
	p := New(testTracker(), testPricing(), true, nil)

	p.ProcessResponse(context.Background(), rcWithUsage("glm-5.3-flash", 1000, 500))

	out := buf.String()
	for _, key := range []string{"cost_tracking.custom_pricing", "model_database.overrides"} {
		if !strings.Contains(out, key) {
			t.Errorf("hint should name %s\n%s", key, out)
		}
	}
}

// A call that cannot spend, such as a delete, is not refused: a key out of
// budget can still clean up what it pays to keep.
func TestPlugin_NoSpendCallIsNotRefused(t *testing.T) {
	tracker := testTracker()
	p := New(tracker, testPricing(), true, nil)
	tracker.RecordSpend("", "alice", "", "gpt-4o", nil, 500.00)

	rc := makeRC("gpt-4o", "openai", map[string]string{"auth_key_owner": "alice"})
	if result := p.ProcessRequest(context.Background(), rc); result.Error == nil {
		t.Fatal("control: a call that can spend should be refused")
	}
	rc = makeRC("gpt-4o", "openai", map[string]string{"auth_key_owner": "alice"})
	rc.Flags.NoSpend = true
	if result := p.ProcessRequest(context.Background(), rc); result.Error != nil {
		t.Fatalf("a call that cannot spend was refused: %v", result.Error.Message)
	}
}

func TestPerOrg_RestartSeedsEachCounterFromOwnPeriod(t *testing.T) {
	const orgID = "org-1"
	for _, order := range []string{"config-first", "summary-first", "default-then-config-then-shorter"} {
		t.Run(order, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				store := tenant.NewStore()
				p := New(nil, testPricing(), true, store)
				ledger := newKeySeedRecorder()
				p.SetRedisBudget(ledger)
				restore := p.NewStartupRestore()

				var requested []string
				restore.SetPeriodLoader(func(period string) {
					requested = append(requested, period)
				}, "monthly")
				store.SetOnChange(func(id string) {
					p.InvalidateOrg(id)
					restore.ConfigChanged(id)
				})

				budgets := &tenant.BudgetsConfig{
					Enabled:       true,
					DefaultPeriod: "monthly",
					OrgLimit:      50,
					OrgPeriod:     "daily",
					HardLimit:     true,
					Keys: map[string]*tenant.BudgetLevelConfig{
						"daily-key":  {Limit: 10, Period: "daily"},
						"weekly-key": {Limit: 20, Period: "weekly"},
					},
					Users: map[string]*tenant.BudgetLevelConfig{
						"alice": {Limit: 10, Period: "daily"},
						"bob":   {Limit: 30, Period: "monthly"},
					},
				}
				now := time.Now().UTC()
				makeSummary := func(period string, spend tenant.OrgSpendSummary) *tenant.SpendSummary {
					return &tenant.SpendSummary{
						Period:      period,
						PeriodStart: budgetpkg.PeriodStart(period, now).Format(time.RFC3339),
						Orgs:        map[string]tenant.OrgSpendSummary{orgID: spend},
					}
				}
				monthly := makeSummary("monthly", tenant.OrgSpendSummary{
					TotalSpend: 200,
					PerModel:   map[string]float64{"gpt-4o": 180},
					PerKey:     map[string]float64{"daily-key": 150, "weekly-key": 150},
					PerUser:    map[string]float64{"alice": 90, "bob": 25},
				})
				weekly := makeSummary("weekly", tenant.OrgSpendSummary{
					TotalSpend: 80,
					PerKey:     map[string]float64{"weekly-key": 12},
				})
				daily := makeSummary("daily", tenant.OrgSpendSummary{
					TotalSpend: 14,
					PerModel:   map[string]float64{"gpt-4o": 8},
					PerKey:     map[string]float64{"daily-key": 7},
					PerUser:    map[string]float64{"alice": 6},
				})
				loadConfig := func() {
					store.MergeBulk(map[string]*tenant.OrgConfig{orgID: {Budgets: budgets}}, map[string]struct{}{orgID: {}})
				}

				switch order {
				case "config-first":
					loadConfig()
					if !slices.Equal(requested, []string{"daily", "weekly"}) {
						t.Fatalf("requested periods = %v, want [daily weekly]", requested)
					}
					restore.RestorePeriod("monthly", monthly)
					restore.RestorePeriod("daily", daily)
					restore.RestorePeriod("weekly", weekly)
				case "summary-first":
					restore.RestorePeriod("monthly", monthly)
					restore.RestorePeriod("daily", daily)
					restore.RestorePeriod("weekly", weekly)
					if len(ledger.seeds) != 0 {
						t.Fatal("seeded before loading org config")
					}
					loadConfig()
					if len(requested) != 0 {
						t.Fatalf("requested periods = %v, want none when summaries already arrived", requested)
					}
				case "default-then-config-then-shorter":
					restore.RestorePeriod("monthly", monthly)
					loadConfig()
					if !slices.Equal(requested, []string{"daily", "weekly"}) {
						t.Fatalf("requested periods = %v, want [daily weekly]", requested)
					}
					restore.RestorePeriod("daily", daily)
					restore.RestorePeriod("weekly", weekly)
				}

				wantSeeds := map[[4]string]float64{
					{orgID, "org", "", "daily"}:            14,
					{orgID, "key", "daily-key", "daily"}:   7,
					{orgID, "key", "weekly-key", "weekly"}: 12,
					{orgID, "user", "alice", "daily"}:      6,
					{orgID, "user", "bob", "monthly"}:      25,
				}
				if !maps.Equal(ledger.seeds, wantSeeds) {
					t.Errorf("Redis seeds = %v, want %v", ledger.seeds, wantSeeds)
				}

				clear(ledger.seeds)
				restore.ConfigChanged(orgID)
				if len(ledger.seeds) != 0 {
					t.Errorf("a later config notification replayed seeds: %v", ledger.seeds)
				}

				p.SetRedisBudget(nil) // Check independently seeded in-memory counters.
				for _, tc := range []struct {
					name string
					meta map[string]string
					want string
				}{
					{"daily org", map[string]string{tenant.MetadataKeyOrgID: orgID}, "36.00"},
					{"daily key", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "daily-key"}, "3.00"},
					{"weekly key", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_name": "weekly-key"}, "8.00"},
					{"daily user", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_owner": "alice"}, "4.00"},
					{"monthly user", map[string]string{tenant.MetadataKeyOrgID: orgID, "auth_key_owner": "bob"}, "5.00"},
				} {
					rc := makeRC("gpt-4o", "openai", tc.meta)
					if result := p.ProcessRequest(context.Background(), rc); result.Action != pipeline.Continue {
						t.Fatalf("%s: got %v, want continue", tc.name, result)
					}
					if got := rc.Metadata["org_budget_remaining"]; got != tc.want {
						t.Errorf("%s remaining = %q, want %q", tc.name, got, tc.want)
					}
				}
				_, orgModels := p.getCounterSpend(p.getOrgHierarchy(orgID).getOrCreateCounter("org", ""), "daily", now)
				if got := orgModels["gpt-4o"]; got != 8 {
					t.Errorf("daily org per-model spend = %v, want 8", got)
				}
			})
		})
	}
}
