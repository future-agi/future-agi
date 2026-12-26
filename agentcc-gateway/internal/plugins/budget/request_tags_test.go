package budget

import (
	"context"
	"fmt"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const tagOrg, winterTag = "org-tags", "season:winter"

// The ways a request carries the tag season:winter that a budget did not know
// at first.
var newWays = map[string]func(*models.RequestContext){
	"x-agentcc-tags": func(rc *models.RequestContext) { rc.Agent.Tags = []string{"paid", winterTag} },
	"the request's metadata": func(rc *models.RequestContext) {
		rc.Metadata["season"], rc.CustomMetadataKeys = "winter", []string{"team", "season"}
	},
	"the key's metadata": func(rc *models.RequestContext) { rc.Metadata["key_tag:season"] = "winter" },
}

func firstWay(rc *models.RequestContext) { rc.Metadata["tag:season"] = "winter" }

func tagRC(way func(*models.RequestContext)) *models.RequestContext {
	rc := makeRC("gpt-4o", "acme", map[string]string{"key_org_id": tagOrg})
	if way != nil {
		way(rc)
	}
	return rc
}

func tagStore(level *tenant.BudgetLevelConfig) *tenant.Store {
	return testTenantStore(tagOrg, &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "daily",
		Tags: map[string]*tenant.BudgetLevelConfig{winterTag: level}})
}

func tagSpend(t *testing.T, p *Plugin) float64 {
	t.Helper()
	usd, known := p.LevelSpend(tagOrg, LevelRequestTag, winterTag, "daily")
	if !known {
		t.Fatal("the spend of the tag is not known")
	}
	return usd
}

func TestATagBudgetHoldsEveryRequestWithItsTag(t *testing.T) {
	ways := map[string]func(*models.RequestContext){"metadata tag:season": firstWay}
	for name, way := range newWays {
		ways[name] = way
	}
	for name, way := range ways {
		t.Run(name, func(t *testing.T) {
			p := New(nil, nil, false, tagStore(&tenant.BudgetLevelConfig{Limit: 1, RequestTags: true}))
			settle(p, admit(t, p, tagRC(way)), "0.5")
			settle(p, admit(t, p, tagRC(way)), "0.5")
			err := refuse(t, p, tagRC(way))
			if err.Status != 429 || !strings.Contains(err.Message, "tag 'season:winter' budget exceeded: spent $1.00 of $1.00 daily limit") {
				t.Errorf("refused with %d: %s", err.Status, err.Message)
			}
			// Without the tag, and with another value of it, nothing is refused or counted.
			settle(p, admit(t, p, tagRC(nil)), "5")
			settle(p, admit(t, p, tagRC(func(rc *models.RequestContext) { rc.Agent.Tags = []string{"season:summer", "season"} })), "5")
			if usd := tagSpend(t, p); usd != 1 {
				t.Errorf("counted %v, want 1", usd)
			}
		})
	}
}

func TestATagBudgetFromBeforeCountsThemAndRefusesWhatItDidBefore(t *testing.T) {
	level := &tenant.BudgetLevelConfig{Limit: 1}
	store := tagStore(level)
	p := New(nil, nil, false, store)
	for name, way := range newWays {
		for range 2 {
			settle(p, admit(t, p, tagRC(way)), "0.5")
		}
		// The first way is held to its own spend alone.
		if rc := admit(t, p, tagRC(firstWay)); rc.Metadata["org_budget_blocked"] != "" {
			t.Fatalf("%s: the first way is refused by the others' spend", name)
		}
	}
	if usd := tagSpend(t, p); usd != 3 {
		t.Fatalf("counted %v, want 3", usd)
	}
	settle(p, tagRC(firstWay), "1")
	if err := refuse(t, p, tagRC(firstWay)); !strings.Contains(err.Message, "tag 'season:winter' budget exceeded") {
		t.Errorf("the first way past its limit: %s", err.Message)
	}

	// Saved again: what was counted since is held against the limit at once.
	saved := *level
	saved.RequestTags = true
	store.Set(tagOrg, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "daily",
		Tags: map[string]*tenant.BudgetLevelConfig{winterTag: &saved}}})
	for name, way := range newWays {
		if err := refuse(t, p, tagRC(way)); !strings.Contains(err.Message, "spent $4.00 of $1.00") {
			t.Errorf("%s, after the save: %s", name, err.Message)
		}
	}
}

func TestATagBudgetThatOnlyWarnsNeedsNoNewSave(t *testing.T) {
	soft := false
	p := New(nil, nil, false, tagStore(&tenant.BudgetLevelConfig{Limit: 1, Hard: &soft}))
	settle(p, admit(t, p, tagRC(newWays["x-agentcc-tags"])), "2")
	if rc := admit(t, p, tagRC(newWays["x-agentcc-tags"])); rc.Metadata["org_budget_warning"] != "true" {
		t.Error("no warning past the limit")
	}
}

func TestARequestWithATagInSeveralWaysCountsOnce(t *testing.T) {
	p := New(nil, nil, false, tagStore(&tenant.BudgetLevelConfig{Limit: 10, RequestTags: true}))
	settle(p, admit(t, p, tagRC(func(rc *models.RequestContext) {
		firstWay(rc)
		for _, way := range newWays {
			way(rc)
		}
	})), "0.5")
	if usd := tagSpend(t, p); usd != 0.5 {
		t.Errorf("counted %v, want 0.5", usd)
	}
}

func TestCallsInFlightHoldATagBudget(t *testing.T) {
	p := New(nil, nil, false, tagStore(&tenant.BudgetLevelConfig{Limit: 4, RequestTags: true}))
	p.SetDefaultHold(3)
	way := newWays["x-agentcc-tags"]
	running := admit(t, p, tagRC(way))
	if err := refuse(t, p, tagRC(way)); !strings.Contains(err.Message, "tag 'season:winter' budget: the requests in flight hold") {
		t.Errorf("a second call beside it: %s", err.Message)
	}
	settle(p, running, "1")
	settle(p, admit(t, p, tagRC(way)), "1")
}

// Two gateways share the money held for calls in flight, under the counter that
// the budget is held to.
func TestCallsInFlightOnAnotherGatewayHoldATagBudget(t *testing.T) {
	shared := &recordingHolds{fakeSharedHoldBackend: newFakeSharedHoldBackend()}
	gateway := func() *Plugin {
		p := New(nil, testPricing(), false, tagStore(&tenant.BudgetLevelConfig{Limit: 1, RequestTags: true}))
		p.SetRedisBudget(shared)
		p.SetAdmissionEstimator(fixedEstimate(0.6))
		return p
	}
	one, another := gateway(), gateway()
	way := newWays["x-agentcc-tags"]
	running := admit(t, one, tagRC(way))
	if err := refuse(t, another, tagRC(way)); !strings.Contains(err.Message, "tag 'season:winter' budget") {
		t.Errorf("a call on another gateway beside it: %s", err.Message)
	}
	for key, holds := range shared.holds {
		if len(holds) > 0 && !strings.Contains(fmt.Sprint(key), LevelRequestTag) {
			t.Errorf("held under %v", key)
		}
	}
	settle(one, running, "0.1")
	if n := shared.held(); n != 0 {
		t.Errorf("%d holds are left", n)
	}
	settle(another, admit(t, another, tagRC(way)), "0.1")
}

// A stream can end before its cost is known. Until then it holds the budget of its tag on
// every gateway. The gateway that learns the cost counts it once and gives the hold back.
func TestAWaitingCallHoldsATagBudgetUntilItsCost(t *testing.T) {
	for name, way := range map[string]func(*models.RequestContext){
		"x-agentcc-tags": newWays["x-agentcc-tags"], "the first way": firstWay,
	} {
		t.Run(name, func(t *testing.T) {
			prefix := crossReplicaPrefix(t, crossReplicaRedisClient(t))
			gateway := func() *Plugin {
				p := New(nil, testPricing(), false, tagStore(&tenant.BudgetLevelConfig{Limit: 1, RequestTags: true}))
				p.SetRedisBudget(redisstate.NewBudgetStore(crossReplicaRedisClient(t), prefix))
				p.SetAdmissionEstimator(fixedEstimate(0.6))
				return p
			}
			one, another := gateway(), gateway()
			booking := waiting(t, one, admit(t, one, tagRC(way)))
			if err := another.Keep(context.Background(), booking, time.Hour); err != nil {
				t.Errorf("the hold does not live on: %v", err)
			}
			if err := refuse(t, another, tagRC(way)); err.Code != "budget_throttled" {
				t.Errorf("a call beside it: %s %s", err.Code, err.Message)
			}
			for _, again := range []bool{false, true} {
				if err := another.Book(context.Background(), "late:tag", again, booking, 200_000); err != nil {
					t.Fatal(err)
				}
				if usd := tagSpend(t, one); usd != 0.2 {
					t.Errorf("booked again %v: counted %v, want 0.2", again, usd)
				}
			}
			if res := one.ProcessRequest(context.Background(), tagRC(way)); res.Error != nil {
				t.Errorf("it is held although its cost is counted: %s", res.Error.Message)
			}
		})
	}
}

func TestTheSpendOfATagIsTheLargerCount(t *testing.T) {
	p := New(nil, nil, false, tagStore(&tenant.BudgetLevelConfig{Limit: 10}))
	p.countsSince = time.Time{} // as if it had counted the whole period
	spend := func() float64 {
		t.Helper()
		usd, known, since := p.TagSpend(tagOrg, winterTag, "daily")
		if !known || !since.IsZero() {
			t.Fatalf("known %v, since %v", known, since)
		}
		return usd
	}
	settle(p, admit(t, p, tagRC(firstWay)), "2")
	settle(p, admit(t, p, tagRC(newWays["x-agentcc-tags"])), "1")
	if usd := spend(); usd != 3 {
		t.Errorf("both forms: %v, want 3", usd)
	}
	// What the first form alone had counted before the update.
	p.getOrgHierarchy(tagOrg).getOrCreateCounter(levelTag, winterTag).totalSpend = 8
	if usd := spend(); usd != 8 {
		t.Errorf("the first form counted more: %v, want 8 and not the sum", usd)
	}
}

func TestAGatewayWithoutASharedLedgerSaysFromWhenItCounts(t *testing.T) {
	p := New(nil, nil, false, tagStore(&tenant.BudgetLevelConfig{Limit: 10}))
	settle(p, admit(t, p, tagRC(newWays["x-agentcc-tags"])), "2")
	if _, known, since := p.TagSpend(tagOrg, winterTag, "daily"); known || !since.Equal(p.countsSince) || since.IsZero() {
		t.Errorf("started inside the day: known %v, since %v", known, since)
	}
	if _, known, _ := p.TagSpend(tagOrg, winterTag, "total"); known {
		t.Error("a budget that never starts again is known after a start")
	}

	// The next day it has counted from its beginning on.
	started := p.countsSince
	p.now = func() time.Time { return started.Add(24 * time.Hour) }
	settle(p, admit(t, p, tagRC(newWays["x-agentcc-tags"])), "1")
	if usd, known, _ := p.TagSpend(tagOrg, winterTag, "daily"); !known || usd != 1 {
		t.Errorf("the next day: %v, known %v", usd, known)
	}

	// With a shared ledger the count outlives a start.
	p.now = time.Now
	p.SetRedisBudget(&recordingHolds{fakeSharedHoldBackend: newFakeSharedHoldBackend()})
	if _, known, _ := p.TagSpend(tagOrg, winterTag, "daily"); !known {
		t.Error("not known with a shared ledger")
	}
}

func TestAFallbackModelIsHeldToItsTagBudget(t *testing.T) {
	p := New(nil, nil, false, tagStore(&tenant.BudgetLevelConfig{RequestTags: true, PerModel: map[string]float64{"gpt-4o-mini": 1}}))
	way := newWays["the request's metadata"]
	mini := tagRC(way)
	mini.Model = "gpt-4o-mini"
	settle(p, admit(t, p, mini), "1")
	rc := admit(t, p, tagRC(way))
	if err := p.CheckHop(context.Background(), rc, "acme", "gpt-4o-mini"); err == nil || !strings.Contains(err.Message, "tag 'season:winter' per-model budget exceeded") {
		t.Errorf("fallback to a model whose budget is spent: %v", err)
	}
}

func TestVideoCountsATagBudgetAndIsHeldToASavedOne(t *testing.T) {
	limits := func(level *tenant.BudgetLevelConfig) map[string]float64 {
		got := map[string]float64{}
		b := &tenant.BudgetsConfig{Enabled: true, Tags: map[string]*tenant.BudgetLevelConfig{winterTag: level}}
		for _, s := range HierarchyScopes(b, tagRC(newWays["the key's metadata"])) {
			got[s.Level+"/"+s.Key] = s.Limit
		}
		return got
	}
	if got, want := limits(&tenant.BudgetLevelConfig{Limit: 2}), map[string]float64{"request_tag/season:winter": 0}; !reflect.DeepEqual(got, want) {
		t.Errorf("a budget from before: %v, want %v", got, want)
	}
	if got, want := limits(&tenant.BudgetLevelConfig{Limit: 2, RequestTags: true}), map[string]float64{"request_tag/season:winter": 2}; !reflect.DeepEqual(got, want) {
		t.Errorf("a saved one: %v, want %v", got, want)
	}
}
