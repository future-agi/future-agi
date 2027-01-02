package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestGlobalOrgSpendRestore(t *testing.T) {
	tracker := budget.NewTracker(config.BudgetsConfig{Org: &config.BudgetLevelConfig{Period: "monthly"}})
	start := budget.PeriodStart("monthly", time.Now().UTC())
	summary := &tenant.SpendSummary{
		Period: "monthly", PeriodStart: start.Format(time.RFC3339),
		Orgs: map[string]tenant.OrgSpendSummary{
			"one": {TotalSpend: 5, PerModel: map[string]float64{"shared": 3, "a": 2}},
			"two": {TotalSpend: 7, PerModel: map[string]float64{"shared": 6, "b": 1}},
		},
	}
	wantModels := map[string]float64{"shared": 9, "a": 2, "b": 1}
	for i := 0; i < 2; i++ {
		seedGlobalOrgSpend(tracker, "monthly", "monthly", summary)
		total, models := tracker.GetSpend("org", "")
		if total != 12 || !reflect.DeepEqual(models, wantModels) {
			t.Fatalf("restore %d: got %v %v, want 12 %v", i+1, total, models, wantModels)
		}
	}
	summary.PeriodStart = start.AddDate(0, -1, 0).Format(time.RFC3339)
	delete(summary.Orgs, "two")
	seedGlobalOrgSpend(tracker, "monthly", "monthly", summary)
	if total, _ := tracker.GetSpend("org", ""); total != 12 {
		t.Fatalf("previous window changed current spend to %v", total)
	}
}

func TestGlobalOrgSpendRestoreUsesTheConfiguredPeriodName(t *testing.T) {
	// An unrecognised name is tracked as monthly but keyed by its own name.
	tracker := budget.NewTracker(config.BudgetsConfig{Org: &config.BudgetLevelConfig{Period: "billing-cycle"}})
	start := budget.PeriodStart("monthly", time.Now().UTC())
	summary := &tenant.SpendSummary{
		Period: "monthly", PeriodStart: start.Format(time.RFC3339),
		Orgs: map[string]tenant.OrgSpendSummary{"one": {TotalSpend: 4}},
	}
	seedGlobalOrgSpend(tracker, "monthly", "billing-cycle", summary)
	if total, _ := tracker.GetSpend("org", ""); total != 4 {
		t.Fatalf("got %v, want 4", total)
	}
}

func TestSpendSeederSeedsNonDefaultOrgBudgetPeriods(t *testing.T) {
	now := time.Now().UTC()
	var mu sync.Mutex
	fetches := map[string]int{}
	cp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		period := r.URL.Query().Get("period")
		if period == "" {
			period = "monthly"
		}
		mu.Lock()
		fetches[period]++
		mu.Unlock()
		var summary tenant.SpendSummary
		switch period {
		case "daily":
			summary = tenant.SpendSummary{
				Period:      "daily",
				PeriodStart: budget.PeriodStart("daily", now).Format(time.RFC3339),
				Orgs: map[string]tenant.OrgSpendSummary{
					"org-a": {TotalSpend: 12, PerKey: map[string]float64{"k1": 12}},
					"org-b": {TotalSpend: 4},
				},
			}
		default:
			summary = tenant.SpendSummary{
				Period:      "monthly",
				PeriodStart: budget.PeriodStart("monthly", now).Format(time.RFC3339),
				Orgs: map[string]tenant.OrgSpendSummary{
					"org-a": {TotalSpend: 500, PerKey: map[string]float64{"k1": 500}},
					"org-b": {TotalSpend: 200},
				},
			}
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"status": true, "result": summary})
	}))
	defer cp.Close()

	store := tenant.NewStore()
	if err := store.Set("org-a", &tenant.OrgConfig{
		Budgets: &tenant.BudgetsConfig{
			Enabled:       true,
			HardLimit:     true,
			DefaultPeriod: "monthly",
			OrgLimit:      10,
			OrgPeriod:     "daily",
			Keys:          map[string]*tenant.BudgetLevelConfig{"k1": {Limit: 10, Period: "daily"}},
		},
	}); err != nil {
		t.Fatal(err)
	}
	if err := store.Set("org-b", &tenant.OrgConfig{
		Budgets: &tenant.BudgetsConfig{
			Enabled:       true,
			HardLimit:     true,
			DefaultPeriod: "monthly",
			OrgLimit:      10,
			OrgPeriod:     "daily",
		},
	}); err != nil {
		t.Fatal(err)
	}

	cfg := config.DefaultConfig()
	cfg.ControlPlane.URL = cp.URL
	cfg.ControlPlane.AdminToken = "test-token"
	cfg.Budgets.DefaultPeriod = "monthly"

	plugin, tracker := buildBudgetPlugin(cfg, store, nil)
	seeder := newSpendSeeder(cfg, store, plugin, tracker, nil, nil, nil).stopOn(context.Background())
	seeder.run()

	mu.Lock()
	dailyFetches := fetches["daily"]
	monthlyFetches := fetches["monthly"]
	mu.Unlock()
	if monthlyFetches != 1 || dailyFetches != 1 {
		t.Fatalf("fetches = monthly:%d daily:%d, want 1 each (deduplicated across orgs)", monthlyFetches, dailyFetches)
	}

	// org-a has daily spend 12 >= limit 10 -> blocked on pre-request check.
	rcA := models.AcquireRequestContext()
	defer rcA.Release()
	rcA.Model = "gpt-4o"
	rcA.Metadata[tenant.MetadataKeyOrgID] = "org-a"
	rcA.Metadata["auth_key_name"] = "k1"
	if res := plugin.ProcessRequest(context.Background(), rcA); res.Error == nil {
		t.Fatal("expected org-a daily budget (12/10) to block after startup seed")
	}

	// org-b has daily spend 4 < limit 10 (even though monthly spend is 200) -> allowed!
	rcB := models.AcquireRequestContext()
	defer rcB.Release()
	rcB.Model = "gpt-4o"
	rcB.Metadata[tenant.MetadataKeyOrgID] = "org-b"
	if res := plugin.ProcessRequest(context.Background(), rcB); res.Error != nil {
		t.Fatalf("expected org-b daily budget (4/10) to allow despite monthly spend 200, got: %v", res.Error)
	}
	_ = budgetplugin.OrgSpendSummary{}
}
