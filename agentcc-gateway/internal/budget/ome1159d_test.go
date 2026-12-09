package budget

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// TestOME1159DGlobalBudgetTripsWhenLedgerRefusesWrites: a noeviction Redis
// at its memory cap refuses the global ledger's writes (OOM) while its reads
// still answer. The spend this replica recorded is then only in its local
// counter, and a check must still see it, per total and per model, instead of
// admitting calls on the stale ledger.
func TestOME1159DGlobalBudgetTripsWhenLedgerRefusesWrites(t *testing.T) {
	full := &fakeLedger{readOK: true} // reads answer, writes are refused
	tr := NewTracker(config.BudgetsConfig{Enabled: true, DefaultPeriod: "total", Org: &config.BudgetLevelConfig{
		Limit:    10,
		PerModel: map[string]float64{"video/model": 4},
	}})
	tr.SetGlobalBudgetBackend(full)

	tr.RecordSpend("", "", "", "video/model", nil, 5)
	if _, writes := full.counts(); writes != 1 {
		t.Fatalf("ledger writes=%d, want 1 (refused)", writes)
	}
	r := tr.CheckBudget("", "", "", "video/model", nil)
	if r.Allowed {
		t.Fatalf("per-model budget of 4 admitted after 5 the full ledger refused: %+v", r)
	}

	tr.RecordSpend("", "", "", "other", nil, 6)
	r = tr.CheckBudget("", "", "", "other", nil)
	if r.Allowed || r.BlockedBy != "org:org" {
		t.Fatalf("org budget of 10 admitted after 11 the full ledger refused: %+v", r)
	}
	if got, _ := tr.GetSpend("org", ""); got != 11 {
		t.Fatalf("spend=%v, want 11", got)
	}

	// Other replicas' spend is only in the ledger: when it holds more, it wins.
	full.mu.Lock()
	full.total = 20
	full.mu.Unlock()
	if got, _ := tr.GetSpend("org", ""); got != 20 {
		t.Fatalf("spend=%v, want the ledger's 20", got)
	}
}
