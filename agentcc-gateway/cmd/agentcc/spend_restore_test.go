package main

import (
	"context"
	"maps"
	"reflect"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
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

func TestStartStartupSpendSeedFetchesConfiguredTenantPeriodsOnce(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		store := tenant.NewStore()
		budgetsCfg := config.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "monthly",
			Org:           &config.BudgetLevelConfig{Limit: 100, Period: "daily"},
		}
		tracker := budget.NewTracker(budgetsCfg)
		plugin := budgetplugin.New(tracker, nil, true, store)
		restore := plugin.NewStartupRestore()
		store.SetOnChange(func(id string) {
			plugin.InvalidateOrg(id)
			restore.ConfigChanged(id)
		})

		now := time.Now().UTC()
		var mu sync.Mutex
		fetchCounts := make(map[string]int)
		load := func(_ context.Context, period string) *tenant.SpendSummary {
			mu.Lock()
			fetchCounts[period]++
			mu.Unlock()

			start := budget.PeriodStart(period, now).Format(time.RFC3339)
			switch period {
			case "monthly":
				return &tenant.SpendSummary{
					Period:      "monthly",
					PeriodStart: start,
					Orgs: map[string]tenant.OrgSpendSummary{
						"org-1": {TotalSpend: 200, PerKey: map[string]float64{"weekly-key": 150}, PerUser: map[string]float64{"bob": 25}},
						"org-2": {TotalSpend: 200},
					},
				}
			case "daily":
				return &tenant.SpendSummary{
					Period:      "daily",
					PeriodStart: start,
					Orgs: map[string]tenant.OrgSpendSummary{
						"org-1": {TotalSpend: 14},
						"org-2": {TotalSpend: 4},
					},
				}
			case "weekly":
				return &tenant.SpendSummary{
					Period:      "weekly",
					PeriodStart: start,
					Orgs: map[string]tenant.OrgSpendSummary{
						"org-1": {PerKey: map[string]float64{"weekly-key": 12}},
					},
				}
			default:
				return &tenant.SpendSummary{Period: period, PeriodStart: start, Orgs: map[string]tenant.OrgSpendSummary{}}
			}
		}

		done := startStartupSpendSeed(context.Background(), budgetsCfg, tracker, restore, load)
		store.MergeBulk(map[string]*tenant.OrgConfig{
			"org-1": {
				Budgets: &tenant.BudgetsConfig{
					Enabled:       true,
					DefaultPeriod: "monthly",
					OrgLimit:      50,
					OrgPeriod:     "daily",
					HardLimit:     true,
					Keys:          map[string]*tenant.BudgetLevelConfig{"weekly-key": {Limit: 20, Period: "weekly"}},
					Users:         map[string]*tenant.BudgetLevelConfig{"bob": {Limit: 30, Period: "monthly"}},
				},
			},
			"org-2": {
				Budgets: &tenant.BudgetsConfig{
					Enabled:       true,
					DefaultPeriod: "monthly",
					OrgLimit:      10,
					OrgPeriod:     "daily",
					HardLimit:     true,
				},
			},
		}, map[string]struct{}{"org-1": {}, "org-2": {}})
		<-done
		synctest.Wait()

		wantCounts := map[string]int{"monthly": 1, "daily": 1, "weekly": 1}
		mu.Lock()
		gotCounts := maps.Clone(fetchCounts)
		mu.Unlock()
		if !maps.Equal(gotCounts, wantCounts) {
			t.Fatalf("fetch counts = %v, want %v", gotCounts, wantCounts)
		}

		if total, _ := tracker.GetSpend("org", ""); total != 18 {
			t.Errorf("global daily org spend = %v, want 18", total)
		}

		checkRemaining := func(name string, meta map[string]string, want string) {
			t.Helper()
			rc := &models.RequestContext{Model: "gpt-4o", Provider: "openai", Metadata: meta}
			if result := plugin.ProcessRequest(context.Background(), rc); result.Action != pipeline.Continue {
				t.Fatalf("%s: got %v, want continue", name, result)
			}
			if got := rc.Metadata["org_budget_remaining"]; got != want {
				t.Errorf("%s remaining = %q, want %q", name, got, want)
			}
		}
		checkRemaining("org-1 daily org", map[string]string{tenant.MetadataKeyOrgID: "org-1"}, "36.00")
		checkRemaining("org-1 weekly key", map[string]string{tenant.MetadataKeyOrgID: "org-1", "auth_key_name": "weekly-key"}, "8.00")
		checkRemaining("org-1 monthly user", map[string]string{tenant.MetadataKeyOrgID: "org-1", "auth_key_owner": "bob"}, "5.00")
		checkRemaining("org-2 daily org", map[string]string{tenant.MetadataKeyOrgID: "org-2"}, "6.00")
	})
}
