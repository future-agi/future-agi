package budget

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"testing"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// waiting ends rc's request while its call waits for its cost.
func waiting(t *testing.T, p *Plugin, rc *models.RequestContext) json.RawMessage {
	t.Helper()
	raw, err := p.Booking(rc)
	if err != nil {
		t.Fatal(err)
	}
	rc.Metadata["cost"] = "0.9" // what it is charged when no cost comes
	rc.Billing.WaitsForCost = true
	p.ProcessResponse(context.Background(), rc)
	rc.RunFinalizers()
	return raw
}

// A call that waits holds its budget on every gateway. Another gateway counts it, with
// its cost.
func TestWaitingCallIsCountedByAnotherGateway(t *testing.T) {
	replicas := sharedReplicas(t, 2, &tenant.BudgetLevelConfig{Limit: 1}, fixedEstimate(0.6))
	booking := waiting(t, replicas[0], admit(t, replicas[0], holdRulesRC("gpt-4o")))
	if err := replicas[1].Keep(context.Background(), booking, time.Hour); err != nil {
		t.Fatal(err)
	}
	rdb := crossReplicaRedisClient(t).Redis()
	expiries := rdb.Scan(context.Background(), 0, "*"+holdRulesOrg+":key:"+holdRulesKey+":*:holdexp", 1000).Iterator()
	longest := 0.0
	for expiries.Next(context.Background()) {
		for _, h := range rdb.ZRangeWithScores(context.Background(), expiries.Val(), 0, -1).Val() {
			longest = max(longest, h.Score)
		}
	}
	if err := expiries.Err(); err != nil {
		t.Fatal(err)
	}
	if left := time.Until(time.UnixMilli(int64(longest))); left < 59*time.Minute {
		t.Errorf("the hold lives for %v, want an hour", left)
	}
	if spent := sharedSpend(t, replicas[0]); spent != 0 {
		t.Fatalf("%v is counted before the cost is known", spent)
	}
	for i, p := range replicas {
		if res := p.ProcessRequest(context.Background(), holdRulesRC("gpt-4o")); res.Error == nil || res.Error.Code != "budget_throttled" {
			t.Fatalf("gateway %d lets a call pass the budget: %v", i, res.Error)
		}
	}
	if err := replicas[1].Book(context.Background(), "late", false, booking, 200_000); err != nil {
		t.Fatal(err)
	}
	if spent := sharedSpend(t, replicas[0]); spent != 0.2 {
		t.Fatalf("%v is counted, want 0.2", spent)
	}
	admit(t, replicas[0], holdRulesRC("gpt-4o")) // the hold is gone
	if err := replicas[1].Keep(context.Background(), booking, time.Hour); err == nil {
		t.Error("Keep does not say that the hold is gone")
	}
}

// A waiting call counts where it would count at the end of its request.
func TestWaitingCallCountsAtTheSameLevels(t *testing.T) {
	level := func() *tenant.BudgetLevelConfig {
		return &tenant.BudgetLevelConfig{Limit: 100, PerModel: map[string]float64{"gpt-4o": 50, "gpt-4o-mini": 50}}
	}
	levels := map[string]*tenant.BudgetLevelConfig{"a": level(), "b": level(), "env:prod": level()}
	budgets := &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "daily", OrgPeriod: "monthly", OrgLimit: 100,
		Teams: levels, Users: levels, Keys: levels, Tags: levels}
	for name, change := range map[string]func(*models.RequestContext){
		"as asked": func(*models.RequestContext) {},
		"routed":   func(rc *models.RequestContext) { rc.RoutedModel = "gpt-4o-mini" },
		"fallback": func(rc *models.RequestContext) { rc.FallbackModel = "gpt-4o-mini" },
		"no team":  func(rc *models.RequestContext) { delete(rc.Metadata, "key_team") },
	} {
		t.Run(name, func(t *testing.T) {
			counted := func(end func(*Plugin, *models.RequestContext)) string {
				node := &config.BudgetLevelConfig{Limit: 100, PerModel: map[string]float64{"gpt-4o": 50, "gpt-4o-mini": 50}}
				tracker := budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly", Org: node})
				p := New(tracker, testPricing(), true, testTenantStore("org-1", budgets))
				rc := makeRC("gpt-4o", "acme", map[string]string{"key_org_id": "org-1", "key_team": "a", "auth_key_owner": "b", "auth_key_name": "a", "auth_key_id": "b", "tag:env": "prod"})
				rc.UserID = "a"
				change(rc)
				end(p, admit(t, p, rc))
				out := ""
				for _, l := range [][2]string{{"org", ""}, {"team", "a"}, {"user", "a"}, {"user", "b"}, {"key", "a"}, {"key", "b"}, {"tag", "env:prod"}} {
					total, perModel := p.getCounterSpend(p.getOrgHierarchy("org-1").getOrCreateCounter(l[0], l[1]), "daily", time.Now())
					out += fmt.Sprintln(l, total, perModel)
				}
				for _, model := range []string{"gpt-4o", "gpt-4o-mini"} {
					out += fmt.Sprintln(model, tracker.CheckBudgetUsers("", nil, "", model, nil).Remaining)
				}
				return out
			}
			want := counted(func(p *Plugin, rc *models.RequestContext) { settle(p, rc, "0.25") })
			got := counted(func(p *Plugin, rc *models.RequestContext) {
				if err := p.Book(context.Background(), "late", false, waiting(t, p, rc), 250_000); err != nil {
					t.Fatal(err)
				}
			})
			if got != want {
				t.Errorf("a waiting call counts\n%swant\n%s", got, want)
			}
		})
	}
}

// A cost that comes in a new period counts there.
func TestWaitingCallIsCountedInThePeriodOfItsCost(t *testing.T) {
	limit := &tenant.BudgetLevelConfig{Limit: 1}
	clock := &r7Clock{t: r7Now}
	alone := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, keyBudget(limit)))
	alone.now = clock.now
	alone.SetAdmissionEstimator(fixedEstimate(0.6))
	shared := sharedReplicas(t, 1, limit, fixedEstimate(0.6))[0]
	for name, tc := range map[string]struct {
		p      *Plugin
		endDay func()
	}{
		"one gateway": {alone, func() { clock.add(24 * time.Hour) }},
		"shared": {shared, func() { // the store has no clock to set, so what it holds becomes that of an older day
			rdb := crossReplicaRedisClient(t).Redis()
			keys := rdb.Keys(context.Background(), "*"+holdRulesOrg+":key:"+holdRulesKey+":*").Val()
			if len(keys) == 0 {
				t.Fatal("nothing is held")
			}
			for _, key := range keys {
				rdb.Rename(context.Background(), key, regexp.MustCompile(`\d{4}-\d\d-\d\d`).ReplaceAllString(key, "2020-01-01"))
			}
		}},
	} {
		t.Run(name, func(t *testing.T) {
			p := tc.p
			booking := waiting(t, p, admit(t, p, holdRulesRC("gpt-4o")))
			if err := p.Keep(context.Background(), booking, time.Hour); err != nil {
				t.Errorf("the hold cannot be kept: %v", err)
			}
			if name == "shared" {
				refuse(t, p, holdRulesRC("gpt-4o"))
			}
			tc.endDay()
			admit(t, p, holdRulesRC("gpt-4o")).RunFinalizers() // the old hold holds nothing in the new day
			if err := p.Book(context.Background(), "late", false, booking, 200_000); err != nil {
				t.Fatal(err)
			}
			if spent, _ := p.LevelSpend(holdRulesOrg, "key", holdRulesKey, "daily"); spent != 0.2 {
				t.Errorf("the new day counts %v, want 0.2", spent)
			}
			admit(t, p, holdRulesRC("gpt-4o"))
		})
	}
}

func TestDamagedBookingIsNotCounted(t *testing.T) {
	p, _ := sharedHoldPlugin(&tenant.BudgetLevelConfig{Limit: 5})
	if p.Keep(context.Background(), []byte("{"), time.Hour) == nil || p.Book(context.Background(), "late", false, []byte("{"), 5) == nil {
		t.Error("no error for a booking that cannot be read")
	}
}

// Only a stream can wait for its cost, and a strict cap refuses every stream. So Booking
// leaves strict caps out.
func TestStrictCapRefusesAStream(t *testing.T) {
	rc := capMoneyRequest(t, "org-a", "key-a", false)
	rc.IsStream = true
	if err := QualifyCapChat(rc, nil, 0, 100); err == nil || err.Code != "call_cap_unenforceable" {
		t.Errorf("a stream under a strict cap: %v", err)
	}
}
