package budget

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestSeedHoldEndsPeriodByPeriod(t *testing.T) {
	store := tenant.NewStore()
	if err := store.Set("org", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, HardLimit: true, OrgPeriod: "daily",
		Teams: map[string]*tenant.BudgetLevelConfig{"eng": {Limit: 5, Period: "weekly"}, "ops": {Limit: 5, Period: "fortnightly"}}}}); err != nil {
		t.Fatal(err)
	}
	p := New(nil, NewPricingLookup(nil), false, store)
	// held is what the first attempt and a fallback hop answer for a team.
	held := func(team string) [2]bool {
		rc := &models.RequestContext{Model: "gpt-4o", Provider: "openai",
			Metadata: map[string]string{tenant.MetadataKeyOrgID: "org", "key_team": team}}
		return [2]bool{p.ProcessRequest(context.Background(), rc).Error != nil,
			p.CheckHop(context.Background(), rc, "openai", "gpt-4o-mini") != nil}
	}
	want := func(when string, eng, ops bool) {
		t.Helper()
		if got := held("eng"); got != [2]bool{eng, eng} {
			t.Errorf("%s: the team with a weekly budget is held %v, want %v", when, got, eng)
		}
		if got := held("ops"); got != [2]bool{ops, ops} {
			t.Errorf("%s: the team with a budget of an unknown period, so monthly, is held %v, want %v", when, got, ops)
		}
	}
	p.RequireSpendSeed()
	want("before the seed", true, true)
	p.SpendSeedRead([]string{"daily"}, []string{"monthly", "weekly"})
	want("daily read", true, true)
	p.SpendSeedRead([]string{"daily", "monthly"}, []string{"weekly"})
	want("daily and monthly read", true, false)
	p.SpendSeedRead([]string{"daily", "monthly", "weekly"}, nil)
	want("all read", false, false)
	if held, _ := p.SpendSeedHold(); held || !p.SpendSeeding() {
		t.Error("with nothing left, the seed holds nothing but has not ended")
	}
	p.MarkSpendSeeded()
	want("after the seed", false, false)
	if p.SpendSeeding() {
		t.Error("the seed has not ended")
	}
}
