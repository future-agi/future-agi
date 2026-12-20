package main

// A node whose default period is daily has a key budgeted monthly. Its
// start-up seed reads the monthly summary as well, so after a restart the
// monthly key holds its monthly spend.

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestStartUpSeedReadsTheMonthlySummaryForAMonthlyLevelUnderADailyDefault(t *testing.T) {
	var mu sync.Mutex
	asked := map[string]int{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		p := r.URL.Query().Get("period")
		mu.Lock()
		asked[p]++
		mu.Unlock()
		spend := 1.0
		if p == "monthly" {
			spend = 9
		}
		fmt.Fprintf(w, `{"status":true,"result":{"period":%q,"period_start":%q,"orgs":{"org-a":{"total_spend":%v,"per_key":{"monthly-key":%v},"per_user":{},"per_model":{},"per_team":{},"per_tag":{}}}}}`,
			p, logspool.PeriodStart(p, time.Now()).Format(time.RFC3339), spend, spend)
	}))
	t.Cleanup(srv.Close)

	cfg := config.DefaultConfig()
	cfg.ControlPlane.URL = srv.URL
	cfg.Budgets = config.BudgetsConfig{
		Enabled: true, DefaultPeriod: "daily",
		Keys: map[string]config.BudgetLevelConfig{"monthly-key": {Limit: 10, Period: "monthly"}},
	}
	tenants := tenant.NewStore()
	plugin, tracker := buildBudgetPlugin(cfg, tenants, nil)
	if plugin == nil || tracker == nil {
		t.Fatal("no budget plugin or node tracker with the node's budgets on")
	}
	seedBudgetSpend(cfg, tenants, plugin, tracker, nil, nil, nil)

	mu.Lock()
	monthlyReads := asked["monthly"]
	mu.Unlock()
	if monthlyReads == 0 {
		t.Fatal("the start-up seed never read the monthly summary for a monthly level under a daily default")
	}
	if got, _ := tracker.GetSpend("key", "monthly-key"); got != 9 {
		t.Fatalf("monthly key after the start-up seed = %v, want the monthly 9 (not the daily 1, not 0)", got)
	}
}
