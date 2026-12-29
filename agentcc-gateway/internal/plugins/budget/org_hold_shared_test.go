package budget

import (
	"context"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// recordingHolds is the shared ledger; it notes each hold's lifetime and,
// with loseReplies, places the hold but gives no answer, as when Redis is too
// slow to reply in time.
type recordingHolds struct {
	*fakeSharedHoldBackend
	ttls        []time.Duration
	loseReplies bool
}

func (r *recordingHolds) ReserveHold(org, level, key, period, model, holdID string, amount, limit, modelLimit float64, ttl time.Duration, admitLone bool, modelAliases ...string) (float64, bool, bool) {
	r.ttls = append(r.ttls, ttl)
	total, allowed, ok := r.fakeSharedHoldBackend.ReserveHold(org, level, key, period, model, holdID, amount, limit, modelLimit, ttl, admitLone, modelAliases...)
	if r.loseReplies {
		return -1, false, false
	}
	return total, allowed, ok
}

func (r *recordingHolds) held() (n int) {
	r.mu.Lock()
	defer r.mu.Unlock()
	for _, holds := range r.holds {
		n += len(holds)
	}
	return n
}

func sharedHoldPlugin(level *tenant.BudgetLevelConfig) (*Plugin, *recordingHolds) {
	shared := &recordingHolds{fakeSharedHoldBackend: newFakeSharedHoldBackend()}
	p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, keyBudget(level)))
	p.SetRedisBudget(shared)
	p.SetAdmissionEstimator(fixedEstimate(0.5))
	return p, shared
}

// A shared hold lives past the end of its call, however long the call may run.
func TestSharedHoldOutlivesItsCall(t *testing.T) {
	p, shared := sharedHoldPlugin(&tenant.BudgetLevelConfig{Limit: 5})
	p.SetMaxCallTime(7 * time.Minute)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Minute)
	defer cancel()
	for _, call := range []struct {
		ctx context.Context
		end time.Duration
	}{{ctx, 20 * time.Minute}, {context.Background(), 7 * time.Minute}} {
		if res := p.ProcessRequest(call.ctx, holdRulesRC("gpt-4o")); res.Error != nil {
			t.Fatal(res.Error)
		}
		if got := shared.ttls[len(shared.ttls)-1]; got <= call.end || got > call.end+orgHoldGrace {
			t.Errorf("a call that may run %v is held for %v", call.end, got)
		}
	}
}

// Redis may have placed a hold whose reply never came: the release still takes
// it back.
func TestSharedHoldWithALostReplyIsReleased(t *testing.T) {
	p, shared := sharedHoldPlugin(&tenant.BudgetLevelConfig{Limit: 5})
	shared.loseReplies = true
	rc := admit(t, p, holdRulesRC("gpt-4o"))
	if shared.held() != 1 {
		t.Fatal("fixture: no hold was placed")
	}
	settle(p, rc, "0.1")
	if n := shared.held(); n != 0 {
		t.Fatalf("%d holds left after the call settled", n)
	}
}

// A level that limits other models only holds nothing for this one.
func TestLevelWithNoLimitForTheModelHoldsNothing(t *testing.T) {
	level := &tenant.BudgetLevelConfig{PerModelAlone: true, PerModel: map[string]float64{"claude-sonnet-4": 1}}
	p, shared := sharedHoldPlugin(level)
	admit(t, p, holdRulesRC("gpt-4o"))
	if n := shared.held(); n != 0 {
		t.Fatalf("%d holds for a model with no limit, want none", n)
	}
	admit(t, p, holdRulesRC("claude-sonnet-4"))
	if n := shared.held(); n != 1 {
		t.Fatalf("%d holds for the model with a limit, want 1", n)
	}
}
