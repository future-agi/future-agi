package budget

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestLevelSpendIsWhatTheBudgetCounted(t *testing.T) {
	clock := &r7Clock{t: r7Now}
	p := New(nil, nil, false, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{Limit: 10})))
	p.now = clock.now
	p.SetDefaultHold(3)
	want := func(usd float64) {
		t.Helper()
		if got, known := p.LevelSpend(holdRulesOrg, "key", holdRulesKey, "daily"); got != usd || !known {
			t.Fatalf("LevelSpend = %v, %v; want %v, true", got, known, usd)
		}
	}

	want(0) // before the first call
	settle(p, admit(t, p, holdRulesRC("gpt-4o")), "2.5")
	want(2.5)

	running := admit(t, p, holdRulesRC("gpt-4o"))
	want(2.5) // the money held for a call in flight is not spent
	settle(p, running, "1")
	want(3.5)

	if got, _ := p.LevelSpend(holdRulesOrg, "key", "key_other", "daily"); got != 0 {
		t.Errorf("another key's spend = %v, want 0", got)
	}
	if got, _ := p.LevelSpend("org-other", "key", holdRulesKey, "daily"); got != 0 {
		t.Errorf("another organization's spend = %v, want 0", got)
	}

	clock.add(24 * time.Hour)
	want(0) // a new period
}

func TestLevelSpendIsUnknownWhenItCouldBeTooLow(t *testing.T) {
	newPlugin := func() *Plugin {
		return New(nil, nil, false, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{Limit: 10})))
	}
	for name, failMode := range map[string]string{"calls wait for it": "", "calls do not wait for it": "open"} {
		t.Run("the period is not read after a start, "+name, func(t *testing.T) {
			budgets := keyBudget(&tenant.BudgetLevelConfig{Limit: 10})
			budgets.FailMode = failMode
			p := New(nil, nil, false, testTenantStore(holdRulesOrg, budgets))
			want := func(period string, known bool) {
				t.Helper()
				if got, k := p.LevelSpend(holdRulesOrg, "key", holdRulesKey, period); got != 0 || k != known {
					t.Fatalf("LevelSpend over a %s period = %v, %v; want 0, %v", period, got, k, known)
				}
			}
			p.RequireSpendSeed()
			want("monthly", false)
			want("daily", false)
			p.SpendSeedRead("", "monthly")
			want("monthly", true)
			want("daily", false)
			p.SpendSeedRead(holdRulesOrg, "daily")
			want("daily", true)
			p.HoldLateOrg("org-late")
			if _, known := p.LevelSpend("org-late", "key", holdRulesKey, "monthly"); known {
				t.Fatal("known for an organization whose settings came late")
			}
		})
	}
	for _, tc := range []struct {
		name              string
		available, readOK bool
	}{{"the shared ledger is down", false, false}, {"the shared ledger cannot be read", true, false}} {
		t.Run(tc.name, func(t *testing.T) {
			p := newPlugin()
			ledger := &outageLedger{available: tc.available, readOK: tc.readOK, total: 4}
			p.SetRedisBudget(ledger)
			if got, known := p.LevelSpend(holdRulesOrg, "key", holdRulesKey, "daily"); known || got != 0 {
				t.Fatalf("LevelSpend = %v, %v; want 0, false", got, known)
			}
			ledger.mu.Lock()
			ledger.available, ledger.readOK = true, true
			ledger.mu.Unlock()
			if got, known := p.LevelSpend(holdRulesOrg, "key", holdRulesKey, "daily"); !known || got != 4 {
				t.Fatalf("LevelSpend = %v, %v; want the shared ledger's 4, true", got, known)
			}
		})
	}
}
