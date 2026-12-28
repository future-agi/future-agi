package budget

// The hold metrics an operator alerts on: agentcc_budget_held_seconds runs
// while the start-up seed holds the blocking budgets, and
// agentcc_budget_late_held_orgs counts the orgs still held after it because
// their config arrived late (HoldLateOrg), until each is released.

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func seedGauge(t *testing.T, fams []metrics.Family, name string) float64 {
	t.Helper()
	for _, f := range fams {
		if f.Name != name {
			continue
		}
		if f.Type != "gauge" || len(f.Samples) != 1 {
			t.Fatalf("%s = %+v, want one gauge sample", name, f)
		}
		return f.Samples[0].Value
	}
	t.Fatalf("%s missing from %+v", name, fams)
	return 0
}

func TestSpendSeedMetricsReportTheHoldAndLateHeldOrgs(t *testing.T) {
	p := New(nil, NewPricingLookup(nil), false, tenant.NewStore())

	fams := p.SpendSeedMetrics()
	if v := seedGauge(t, fams, "agentcc_budget_spend_seeded"); v != 1 {
		t.Fatalf("agentcc_budget_spend_seeded before any hold = %v, want 1", v)
	}
	if v := seedGauge(t, fams, "agentcc_budget_held_seconds"); v != 0 {
		t.Fatalf("agentcc_budget_held_seconds before any hold = %v, want 0", v)
	}
	if v := seedGauge(t, fams, "agentcc_budget_late_held_orgs"); v != 0 {
		t.Fatalf("agentcc_budget_late_held_orgs before any hold = %v, want 0", v)
	}

	p.RequireSpendSeed()
	time.Sleep(5 * time.Millisecond)
	heldFams := p.SpendSeedMetrics()
	if v := seedGauge(t, heldFams, "agentcc_budget_spend_seeded"); v != 0 {
		t.Fatalf("agentcc_budget_spend_seeded while held = %v, want 0", v)
	}
	if v := seedGauge(t, heldFams, "agentcc_budget_held_seconds"); v <= 0 {
		t.Fatalf("agentcc_budget_held_seconds while held = %v, want > 0", v)
	}

	p.MarkSpendSeeded()
	p.HoldLateOrg("org-late-a")
	p.HoldLateOrg("org-late-b")
	p.HoldLateOrg("org-late-a")
	fams = p.SpendSeedMetrics()
	if v := seedGauge(t, fams, "agentcc_budget_spend_seeded"); v != 1 {
		t.Fatalf("agentcc_budget_spend_seeded once seeded = %v, want 1", v)
	}
	if v := seedGauge(t, fams, "agentcc_budget_held_seconds"); v != 0 {
		t.Fatalf("agentcc_budget_held_seconds once seeded = %v, want 0", v)
	}
	if v := seedGauge(t, fams, "agentcc_budget_late_held_orgs"); v != 2 {
		t.Fatalf("agentcc_budget_late_held_orgs with two late orgs = %v, want 2", v)
	}
	if held, _ := p.SpendSeedHold(); held {
		t.Fatal("SpendSeedHold reports the whole hold for late orgs only")
	}

	p.ReleaseLateOrg("org-late-a")
	p.ReleaseLateOrg("org-late-b")
	if v := seedGauge(t, p.SpendSeedMetrics(), "agentcc_budget_late_held_orgs"); v != 0 {
		t.Fatalf("agentcc_budget_late_held_orgs once released = %v, want 0", v)
	}
}
