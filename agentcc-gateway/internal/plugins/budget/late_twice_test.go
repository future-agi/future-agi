package budget

import (
	"context"
	"testing"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A call that waited is booked again when its gateway stopped or stood still before it had
// ended the call. Every gateway then reads its cost once, on the budgets of the
// organization and on those of the config file: the gateway whose settlement the ledger
// took (0), one that books it again (1), and one that never did (2).
func TestALateCallBookedAgainCountsOnce(t *testing.T) {
	type booked struct {
		by    int
		again bool
	}
	for name, order := range map[string][]booked{
		"by the same gateway":                        {{0, false}, {0, true}, {0, true}},
		"by another one":                             {{0, false}, {1, true}, {0, true}, {1, true}},
		"the first one stood still before it booked": {{1, true}, {0, false}},
		"the first one stopped before it booked":     {{1, true}, {1, true}},
	} {
		t.Run(name, func(t *testing.T) {
			p := sharedReplicas(t, 3, &tenant.BudgetLevelConfig{Limit: 1}, fixedEstimate(0.6))
			prefix := crossReplicaPrefix(t, crossReplicaRedisClient(t))
			for _, p := range p {
				p.enabled, p.tracker = true, budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, DefaultPeriod: "weekly",
					Org: &config.BudgetLevelConfig{Limit: 100}, Keys: map[string]config.BudgetLevelConfig{"a}b": {Limit: 100, Period: "total"}}})
				p.tracker.SetGlobalBudgetBackend(redisstate.NewBudgetStore(crossReplicaRedisClient(t), prefix))
			}
			rc := holdRulesRC("gpt-4o")
			rc.Metadata["auth_key_name"] = "a}b"
			booking := waiting(t, p[0], admit(t, p[0], rc))
			reads := func(when any, want float64) {
				t.Helper()
				for i, p := range p {
					counter := p.getOrgHierarchy(holdRulesOrg).getOrCreateCounter("key", holdRulesKey)
					org, _ := p.getCounterSpendWithRedis(counter, holdRulesOrg, "key", holdRulesKey, "daily", time.Now())
					node, _ := p.tracker.GetSpend("org", "")
					key, _ := p.tracker.GetSpend("key", "a}b")
					if org != want || node != want || key != want {
						t.Errorf("after %v, gateway %d reads %v, %v and %v; want %v", when, i, org, node, key, want)
					}
				}
			}
			for _, b := range order {
				if err := p[b.by].Book(context.Background(), "late:req", b.again, booking, 250_000); err != nil {
					t.Fatal(err)
				}
				reads(b, 0.25)
			}
			if err := p[1].Book(context.Background(), "late:other", false, booking, 250_000); err != nil {
				t.Fatal(err)
			}
			reads("another call", 0.5)
		})
	}
}

// noLateSpend is a Redis that takes no late booking.
type noLateSpend struct{ *redisstate.BudgetStore }

func (noLateSpend) RecordLateSpend(_, _, _, _, _, _ string, _ float64) bool { return false }

// A second booking that Redis does not take is an error, for the budgets of the
// organization and for those of the config file.
func TestALateCallBookedAgainThatRedisDoesNotTake(t *testing.T) {
	for name, down := range map[string]func(*Plugin, noLateSpend){
		"the organization's": func(p *Plugin, no noLateSpend) { p.redisBudget = no },
		"of the config file": func(p *Plugin, no noLateSpend) { p.tracker.SetGlobalBudgetBackend(no) },
	} {
		t.Run(name, func(t *testing.T) {
			p := sharedReplicas(t, 1, &tenant.BudgetLevelConfig{Limit: 1}, fixedEstimate(0.6))[0]
			p.enabled, p.tracker = true, budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly", Org: &config.BudgetLevelConfig{Limit: 100}})
			booking := waiting(t, p, admit(t, p, holdRulesRC("gpt-4o")))
			if err := p.Book(context.Background(), "late:req", true, booking, 250_000); err != nil {
				t.Fatal(err)
			}
			down(p, noLateSpend{redisstate.NewBudgetStore(crossReplicaRedisClient(t), "unused:")})
			if err := p.Book(context.Background(), "late:req", true, booking, 250_000); err == nil {
				t.Error("no error")
			}
		})
	}
}

// Budgets that no other gateway shares are in the memory of the gateway that booked the
// call. A second booking changes nothing there, and no budget misses the call.
func TestALateCallBookedAgainWithoutRedis(t *testing.T) {
	tracker := budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly", Org: &config.BudgetLevelConfig{Limit: 100}})
	p := New(tracker, testPricing(), true, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{Limit: 1})))
	booking := waiting(t, p, admit(t, p, holdRulesRC("gpt-4o")))
	if err := p.Book(context.Background(), "late:req", false, booking, 250_000); err != nil {
		t.Fatal(err)
	}
	if err := p.Book(context.Background(), "late:req", true, booking, 250_000); err != nil {
		t.Error(err)
	}
	org, _ := p.getCounterSpend(p.getOrgHierarchy(holdRulesOrg).getOrCreateCounter("key", holdRulesKey), "daily", time.Now())
	if node, _ := tracker.GetSpend("org", ""); org != 0.25 || node != 0.25 {
		t.Errorf("reads %v and %v, want 0.25", org, node)
	}
}
