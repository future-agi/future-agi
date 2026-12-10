package main

import (
	"context"
	"fmt"
	"os"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func floorSnapshot(period string) *tenant.SpendSummary {
	return &tenant.SpendSummary{
		Period:      period,
		PeriodStart: budget.PeriodStart(period, time.Now().UTC()).Format(time.RFC3339),
		Orgs: map[string]tenant.OrgSpendSummary{"one": {
			TotalSpend: 50, PerModel: map[string]float64{"model": 45, "other": 5}, PerKey: map[string]float64{"key": 5},
		}},
	}
}

func TestGlobalSpendAfterFetchRecovery(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		budgets := config.BudgetsConfig{Enabled: true, Org: &config.BudgetLevelConfig{Limit: 60}}
		tracker := budget.NewTracker(budgets)
		calls := 0
		fetch := func(_ context.Context, period string) (*tenant.SpendSummary, error) {
			calls++
			if calls == 1 {
				return nil, context.DeadlineExceeded
			}
			return floorSnapshot(period), nil
		}
		ctx, cancel := context.WithTimeout(t.Context(), time.Minute)
		defer cancel()
		done := make(chan bool, 1)
		go func() { done <- runSpendSeed(ctx, budgets, tracker, func(*tenant.SpendSummary) {}, fetch) }()
		synctest.Wait()
		tracker.RecordSpend("", "", "", "model", nil, 60)
		if !<-done || calls != 2 {
			t.Fatal("expected the second fetch to complete the seed")
		}
		if check := tracker.CheckBudget("", "", "", "model", nil); check.Allowed {
			t.Fatal("expected the live spend to exhaust the global limit")
		}
		total, perModel := tracker.GetSpend("org", "")
		if total != 60 || perModel["model"] != 60 || perModel["other"] != 5 {
			t.Fatalf("after seed: total = %v, models = %v; want 60, model:60 and other:5", total, perModel)
		}
	})
}

// The ledger reads an absent balance as zero, including between writes.
type startupFloorLedger struct {
	budgetplugin.RedisBudgetBackend
	write    func(level string) bool
	balances map[string]float64
}

func (l *startupFloorLedger) Available() bool { return true }

func (l *startupFloorLedger) GetSpend(_, level, _, _ string) (float64, map[string]float64, bool) {
	return l.balances[level], nil, true
}

func (l *startupFloorLedger) SeedSpendFloorAt(_, level, _, _ string, _ time.Time, spend float64, _ map[string]float64) bool {
	if !l.write(level) {
		return false
	}
	l.balances[level] = max(l.balances[level], spend)
	return true
}

func TestGlobalSeedWaitsForSharedFloor(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		budgets := config.BudgetsConfig{Enabled: true, Org: &config.BudgetLevelConfig{Limit: 50}}
		tracker := budget.NewTracker(budgets)
		writes := 0
		ledger := &startupFloorLedger{balances: make(map[string]float64), write: func(string) bool {
			writes++
			return writes > 1
		}}
		tracker.SetGlobalBudgetBackend(ledger)
		fetches := 0
		fetch := func(_ context.Context, period string) (*tenant.SpendSummary, error) {
			fetches++
			return floorSnapshot(period), nil
		}
		ctx, cancel := context.WithTimeout(t.Context(), time.Minute)
		defer cancel()
		done := make(chan bool, 1)
		go func() { done <- runSpendSeed(ctx, budgets, tracker, func(*tenant.SpendSummary) {}, fetch) }()
		synctest.Wait()
		if writes != 1 || !tracker.CheckBudget("", "", "", "model", nil).Allowed {
			t.Fatal("expected a readable empty ledger during retry backoff")
		}
		select {
		case <-done:
			t.Fatal("seed completed before the shared write succeeded")
		default:
		}
		if !<-done || fetches != 1 || writes != 2 {
			t.Fatalf("fetches = %d, writes = %d; want one fetch and two writes", fetches, writes)
		}
		if check := tracker.CheckBudget("", "", "", "model", nil); check.Allowed || check.StoreUnavailable {
			t.Fatal("expected the shared floor to exhaust the global limit")
		}
	})
}

func TestTenantSeedWaitsForOutstandingFloors(t *testing.T) {
	for _, order := range []string{"config first", "snapshot first"} {
		t.Run(order, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				store := tenant.NewStore()
				plugin := budgetplugin.New(nil, nil, false, store)
				writes := make(map[string]int)
				ledger := &startupFloorLedger{balances: make(map[string]float64), write: func(level string) bool {
					writes[level]++
					return level != "org" || writes[level] > 1
				}}
				plugin.SetRedisBudget(ledger)
				restore := plugin.NewStartupRestore()
				store.SetOnChange(restore.ConfigChanged)
				configs, snapshots := make(chan struct{}), make(chan struct{})
				loadConfig := func() {
					b := &tenant.BudgetsConfig{Enabled: true, HardLimit: true, OrgLimit: 50, Keys: map[string]*tenant.BudgetLevelConfig{"key": {Limit: 10}}}
					store.MergeBulk(map[string]*tenant.OrgConfig{"one": {Budgets: b}}, map[string]struct{}{"one": {}})
					close(configs)
				}
				loadSnapshot := func() {
					restore.Restore(floorSnapshot("monthly"))
					close(snapshots)
				}
				ctx, cancel := context.WithTimeout(t.Context(), time.Minute)
				defer cancel()
				complete := make(chan struct{})
				go restore.RunSharedFloors(ctx, snapshots, configs, func() { close(complete) })
				if order == "config first" {
					loadConfig()
					loadSnapshot()
				} else {
					loadSnapshot()
					synctest.Wait()
					loadConfig()
				}
				synctest.Wait()
				select {
				case <-complete:
					t.Fatal("seed completed before the shared org floor was written")
				default:
				}
				if n, _, ok := ledger.GetSpend("one", "org", "", "monthly"); !ok || n != 0 || writes["org"] != 1 {
					t.Fatal("expected a readable empty org ledger before the retry")
				}
				select {
				case <-complete:
				case <-ctx.Done():
					t.Fatal("seed did not complete after the org floor recovered")
				}
				if writes["org"] != 2 || writes["key"] != 1 {
					t.Fatalf("floor writes = %v, want org:2 and key:1", writes)
				}
				rc := models.AcquireRequestContext()
				defer rc.Release()
				rc.Metadata = map[string]string{tenant.MetadataKeyOrgID: "one"}
				if result := plugin.ProcessRequest(t.Context(), rc); result.Error == nil || result.Error.Code != "org_budget_exceeded" {
					t.Fatalf("after shared floor: got %v, want org_budget_exceeded", result.Error)
				}
			})
		})
	}
}

func TestLocalSpendReadinessWaitsForPublishedConfigFloor(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		store := tenant.NewStore()
		plugin := budgetplugin.New(nil, nil, false, store)
		restore := plugin.NewStartupRestore()
		published, release := make(chan struct{}), make(chan struct{})
		store.SetOnChange(func(id string) {
			close(published)
			<-release
			plugin.InvalidateOrg(id)
			restore.ConfigChanged(id)
		})
		refresh := func() {
			b := &tenant.BudgetsConfig{Enabled: true, HardLimit: true, OrgLimit: 50}
			store.MergeBulk(map[string]*tenant.OrgConfig{"one": {Budgets: b}}, map[string]struct{}{"one": {}})
		}

		snapshots, configs, ready := make(chan struct{}), make(chan struct{}), make(chan struct{})
		restore.Restore(floorSnapshot("monthly"))
		close(snapshots)
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		go restore.RunSharedFloors(ctx, snapshots, configs, func() { close(ready) })
		go refresh()
		<-published
		refresh() // An identical refresh completes without another config callback.
		close(configs)
		synctest.Wait()
		select {
		case <-ready:
			t.Error("spend readiness must wait for the published config's local balance")
		default:
		}

		close(release)
		synctest.Wait()
		select {
		case <-ready:
		default:
			t.Fatal("expected spend readiness after the config callback restored the balance")
		}
		rc := models.AcquireRequestContext()
		defer rc.Release()
		rc.Metadata = map[string]string{tenant.MetadataKeyOrgID: "one"}
		if result := plugin.ProcessRequest(ctx, rc); result.Error == nil || result.Error.Code != "org_budget_exceeded" {
			t.Fatalf("after local restore: got %v, want org_budget_exceeded", result.Error)
		}
	})
}

func TestTenantFloorRetriesStayInTheirConfiguredWindow(t *testing.T) {
	for _, change := range []string{"rollover", "period change"} {
		t.Run(change, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				if change == "rollover" {
					midnight := budget.PeriodStart("daily", time.Now().UTC()).AddDate(0, 0, 1)
					time.Sleep(time.Until(midnight.Add(-time.Second)))
				}
				store := tenant.NewStore()
				store.Set("one", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 50, OrgPeriod: "daily"}})
				plugin := budgetplugin.New(nil, nil, false, store)
				writes := 0
				plugin.SetRedisBudget(&startupFloorLedger{balances: make(map[string]float64), write: func(string) bool {
					writes++
					return writes > 1
				}})
				restore := plugin.NewStartupRestore()
				restore.ConfigChanged("one")
				restore.Restore(floorSnapshot("daily"))
				if change == "period change" {
					store.Set("one", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 50, OrgPeriod: "monthly"}})
				}
				loaded := make(chan struct{})
				close(loaded)
				restore.RunSharedFloors(t.Context(), loaded, loaded, func() {})
				if writes != 1 {
					t.Fatalf("writes across %s = %d, want one", change, writes)
				}
			})
		})
	}
}

func TestTenantSeedRecoversWithEmptyRedisHash(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR is not set")
	}
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	prefix := fmt.Sprintf("test:startup:floor:%d:", time.Now().UnixNano())
	ledger := redisstate.NewBudgetStore(client, prefix)
	key := prefix + "one:org:0001-01-01"
	if ok, err := client.Redis().SetNX(t.Context(), key, "pending", time.Minute).Result(); err != nil || !ok {
		t.Fatalf("reserve fixture key: ok=%v, err=%v", ok, err)
	}
	defer client.Redis().Del(t.Context(), key)
	store := tenant.NewStore()
	store.Set("one", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 50, DefaultPeriod: "total"}})
	plugin := budgetplugin.New(nil, nil, false, store)
	plugin.SetRedisBudget(ledger)
	restore := plugin.NewStartupRestore()
	restore.ConfigChanged("one")
	restore.Restore(floorSnapshot("total"))
	if err := client.Redis().Del(t.Context(), key).Err(); err != nil {
		t.Fatal(err)
	}
	if total, _, ok := ledger.GetSpend("one", "org", "", "total"); !ok || total != 0 {
		t.Fatalf("empty ledger: total=%v, ok=%v", total, ok)
	}
	loaded := make(chan struct{})
	close(loaded)
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	completed := false
	restore.RunSharedFloors(ctx, loaded, loaded, func() {
		completed = true
		if total, _, ok := ledger.GetSpend("one", "org", "", "total"); !ok || total != 50 {
			t.Errorf("ledger at seed completion: total=%v, ok=%v; want 50", total, ok)
		}
	})
	if !completed {
		t.Fatal("seed did not complete after the ledger recovered")
	}
}

func TestShutdownJoinsConfigTriggeredFloor(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		store := tenant.NewStore()
		plugin := budgetplugin.New(nil, nil, false, store)
		started, release := make(chan struct{}), make(chan struct{})
		plugin.SetRedisBudget(&startupFloorLedger{balances: make(map[string]float64), write: func(string) bool {
			close(started)
			<-release
			return true
		}})
		restore := plugin.NewStartupRestore()
		store.SetOnChange(restore.ConfigChanged)
		snapshot := make(chan struct{})
		loadSnapshots := func() bool {
			restore.Restore(floorSnapshot("monthly"))
			close(snapshot)
			return true
		}
		configs := make(chan struct{})
		syncConfigs := func() {
			<-snapshot
			b := &tenant.BudgetsConfig{Enabled: true, OrgLimit: 50}
			store.MergeBulk(map[string]*tenant.OrgConfig{"one": {Budgets: b}}, map[string]struct{}{"one": {}})
			close(configs)
		}
		done := startSyncWorkers(ctx, restore, configs, syncConfigs, loadSnapshots, func() {})
		<-started
		cancel()
		shutdownCtx, stop := context.WithTimeout(t.Context(), time.Minute)
		defer stop()
		closed := make(chan struct{})
		go closeRedisAfterSync(shutdownCtx, done, func() error {
			close(closed)
			return nil
		})
		synctest.Wait()
		select {
		case <-closed:
			t.Error("Redis closed with a config floor write in flight")
		default:
		}
		close(release)
		<-closed
		if shutdownCtx.Err() != nil {
			t.Error("closing Redis waited past worker completion")
		}
	})
}
