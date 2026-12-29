package budget

// OME-1159: a budget's spend must never read lower than what this gateway
// itself recorded. On Standalone the gateway's Redis never evicts: at its
// memory cap every write is refused (OOM) while reads still answer. The spend
// write after a response then fails, the Redis ledger stops growing, and a
// check that trusted only that ledger would admit calls past the budget for
// as long as the store is full. The local counter, written on every call,
// keeps counting; the check takes the larger of the two.

import (
	"sync"
	"testing"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
)

// fullRedisBudget is a Redis budget ledger whose writes fail (a noeviction
// Redis at its memory cap) while its reads still answer with what it holds.
type fullRedisBudget struct {
	mu    sync.Mutex
	full  bool
	spend map[string]float64
}

func (f *fullRedisBudget) RecordSpend(org, level, key, period, model string, cost float64) (float64, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	k := org + "|" + level + "|" + key
	if f.full {
		return 0, false
	}
	f.spend[k] += cost
	return f.spend[k], true
}

func (f *fullRedisBudget) GetSpend(org, level, key, period string) (float64, map[string]float64, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.spend[org+"|"+level+"|"+key], map[string]float64{}, true
}

func (f *fullRedisBudget) GetSpends(org string, levels []budgetpkg.SpendLevel) []budgetpkg.SpendReading {
	return readEach(f.GetSpend, org, levels)
}

func (f *fullRedisBudget) Available() bool { return true }

func TestOME1159AFullBudgetStoreNeverAdmitsPastTheBudget(t *testing.T) {
	p, store := r7MidPlugin(nil)
	ledger := &fullRedisBudget{spend: map[string]float64{}}
	p.SetRedisBudget(ledger)
	r7SetBudgets(p, store, r7OrgBlock(1))

	r7Spend(t, p, "0.60", nil)
	if res, _ := r7Ask(p, nil); r7Code(res) != "allowed" {
		t.Fatalf("$0.60 of $1 spent: %s, want allowed", r7Code(res))
	}

	// The gateway's Redis reaches its cap: the next spend write is refused.
	ledger.mu.Lock()
	ledger.full = true
	ledger.mu.Unlock()
	r7Spend(t, p, "0.60", nil)

	res, _ := r7Ask(p, nil)
	if code := r7Code(res); code != "org_budget_exceeded" {
		t.Fatalf("$1.20 of $1 spent while the ledger refused writes: %s, want org_budget_exceeded (the check read only the stale ledger)", code)
	}
}

func TestOME1159TheSharedLedgerStillWinsWhenItHoldsMore(t *testing.T) {
	// Another replica's spend is only in Redis: the larger value is Redis's.
	p, store := r7MidPlugin(nil)
	ledger := &fullRedisBudget{spend: map[string]float64{}}
	p.SetRedisBudget(ledger)
	r7SetBudgets(p, store, r7OrgBlock(1))
	ledger.spend[r7Org+"|org|"] = 1.5

	res, _ := r7Ask(p, nil)
	if code := r7Code(res); code != "org_budget_exceeded" {
		t.Fatalf("$1.50 in the shared ledger: %s, want org_budget_exceeded", code)
	}
}
