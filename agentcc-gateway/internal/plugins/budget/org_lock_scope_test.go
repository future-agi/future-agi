package budget

import (
	"context"
	"sync"
	"testing"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// readEach is GetSpends for a ledger in memory, which has no round trip to save.
func readEach(get func(org, level, key, period string) (float64, map[string]float64, bool), org string, levels []budgetpkg.SpendLevel) []budgetpkg.SpendReading {
	readings := make([]budgetpkg.SpendReading, len(levels))
	for i, l := range levels {
		readings[i].Total, readings[i].PerModel, readings[i].OK = get(org, l.Level, l.Key, l.Period)
	}
	return readings
}

// meetingLedger answers a read or a hold only once `want` calls wait in it
// together, so calls that take turns never get an answer.
type meetingLedger struct {
	*fakeSharedHoldBackend
	reads, holds *meeting
}

type meeting struct {
	mu     sync.Mutex
	want   int
	here   int
	all    chan struct{}
	missed bool
}

func newMeeting(want int) *meeting { return &meeting{want: want, all: make(chan struct{})} }

// openMeeting lets every call through at once.
func openMeeting() *meeting {
	m := newMeeting(-1)
	close(m.all)
	return m
}

func (m *meeting) wait() {
	m.mu.Lock()
	if m.here++; m.here == m.want {
		close(m.all)
	}
	m.mu.Unlock()
	select {
	case <-m.all:
	case <-time.After(5 * time.Second):
		m.mu.Lock()
		m.missed = true
		m.mu.Unlock()
	}
}

func (l *meetingLedger) GetSpends(org string, levels []budgetpkg.SpendLevel) []budgetpkg.SpendReading {
	l.reads.wait()
	return readEach(l.GetSpend, org, levels)
}

func (l *meetingLedger) ReserveHold(org, level, key, period, model, holdID string, amount, limit, modelLimit float64, ttl time.Duration, admitLone bool, aliases ...string) (float64, bool, bool) {
	l.holds.wait()
	return l.fakeSharedHoldBackend.ReserveHold(org, level, key, period, model, holdID, amount, limit, modelLimit, ttl, admitLone, aliases...)
}

// Calls of one organization wait for the shared ledger side by side: neither
// the read nor the hold of one makes another wait for its turn.
func TestCallsOfAnOrgWaitForTheLedgerTogether(t *testing.T) {
	const calls = 8
	p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{Limit: 100})))
	p.SetAdmissionEstimator(fixedEstimate(0.25))
	ledger := &meetingLedger{fakeSharedHoldBackend: newFakeSharedHoldBackend(), reads: newMeeting(calls), holds: newMeeting(calls)}
	p.SetRedisBudget(ledger)

	var wg sync.WaitGroup
	for range calls {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if res := p.ProcessRequest(context.Background(), holdRulesRC("m")); res.Error != nil {
				t.Errorf("refused: %s", res.Error.Message)
			}
		}()
	}
	wg.Wait()
	ledger.wantMet(t)
}

func (l *meetingLedger) wantMet(t *testing.T) {
	t.Helper()
	if l.reads.missed {
		t.Error("the ledger reads took turns")
	}
	if l.holds.missed {
		t.Error("the ledger holds took turns")
	}
}

// So do their moves to a dearer model.
func TestMovesOfAnOrgWaitForTheLedgerTogether(t *testing.T) {
	const calls = 8
	p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, keyBudget(&tenant.BudgetLevelConfig{Limit: 100})))
	p.SetAdmissionEstimator(priceList(map[string]float64{"m": 0.1, "dear": 0.6}))
	ledger := &meetingLedger{fakeSharedHoldBackend: newFakeSharedHoldBackend(), reads: openMeeting(), holds: openMeeting()}
	p.SetRedisBudget(ledger)
	var admitted []*models.RequestContext
	for len(admitted) < calls {
		admitted = append(admitted, admit(t, p, holdRulesRC("m")))
	}

	ledger.reads, ledger.holds = newMeeting(calls), newMeeting(calls)
	var wg sync.WaitGroup
	for _, rc := range admitted {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if err := moveTo(p, rc, "dear"); err != nil {
				t.Errorf("refused: %s", err.Message)
			}
		}()
	}
	wg.Wait()
	ledger.wantMet(t)
	if ledger.reads.here != calls || ledger.holds.here != calls {
		t.Errorf("%d reads and %d holds for %d moves of one level", ledger.reads.here, ledger.holds.here, calls)
	}
	wantHeld(t, p, 0.6*calls, nil)
}

// fourLevels is an organization whose own, team, user and key budgets all
// block; the user's is the smallest.
func fourLevels() (*tenant.BudgetsConfig, func() *models.RequestContext) {
	block := func(limit float64) *tenant.BudgetLevelConfig {
		return &tenant.BudgetLevelConfig{Limit: limit, Action: tenant.BudgetActionBlock}
	}
	cfg := &tenant.BudgetsConfig{
		Enabled: true, DefaultPeriod: "daily", OrgLimit: 4, HardLimit: true,
		Teams: map[string]*tenant.BudgetLevelConfig{"team": block(3)},
		Users: map[string]*tenant.BudgetLevelConfig{"user": block(1)},
		Keys:  map[string]*tenant.BudgetLevelConfig{holdRulesKey: block(2)},
	}
	return cfg, func() *models.RequestContext {
		return makeRC("m", "acme", map[string]string{"key_org_id": holdRulesOrg, "auth_key_id": holdRulesKey, "key_team": "team", "auth_key_owner": "user"})
	}
}

// Bursts over several levels and replicas, each settled before the next, never
// spend more than the smallest budget and leave no hold at any level.
func TestBurstsOverFourLevelsNeverOvershoot(t *testing.T) {
	const cost, limit = 0.125, 1.0
	cfg, call := fourLevels()
	prefix := crossReplicaPrefix(t, crossReplicaRedisClient(t))
	replicas := make([]*Plugin, 3)
	for i := range replicas {
		replicas[i] = New(nil, testPricing(), false, testTenantStore(holdRulesOrg, cfg))
		replicas[i].SetRedisBudget(redisstate.NewBudgetStore(crossReplicaRedisClient(t), prefix))
		replicas[i].SetAdmissionEstimator(fixedEstimate(cost))
	}

	served := 0
	for range 6 {
		var (
			wg       sync.WaitGroup
			mu       sync.Mutex
			admitted = map[*models.RequestContext]*Plugin{}
		)
		for i := range 60 {
			wg.Add(1)
			go func() {
				defer wg.Done()
				p, rc := replicas[i%len(replicas)], call()
				if res := p.ProcessRequest(context.Background(), rc); res.Error == nil {
					mu.Lock()
					admitted[rc] = p
					mu.Unlock()
				}
			}()
		}
		wg.Wait()
		if served += len(admitted); float64(served)*cost > limit {
			t.Fatalf("admitted %d calls at $%v under $%v", served, cost, limit)
		}
		for rc, p := range admitted {
			wg.Add(1)
			go func() {
				defer wg.Done()
				settle(p, rc, "0.125")
			}()
		}
		wg.Wait()
	}
	if float64(served)*cost != limit {
		t.Errorf("served %d calls at $%v, want all of $%v used", served, cost, limit)
	}
	for _, p := range replicas {
		hc := p.getOrgHierarchy(holdRulesOrg)
		for _, l := range [][2]string{{"org", ""}, {"team", "team"}, {"user", "user"}, {"key", holdRulesKey}} {
			if held, _ := hc.getOrCreateCounter(l[0], l[1]).currentHeld("daily", p.clock()); held != 0 {
				t.Errorf("%s holds %d micros after every call has ended", l[0], held)
			}
		}
	}
	// A hold left in Redis would refuse a call that takes a whole new budget.
	cfg.Users["user"].Limit, cfg.Keys[holdRulesKey].Limit, cfg.Teams["team"].Limit, cfg.OrgLimit = 2, 2, 2, 2
	replicas[0].SetAdmissionEstimator(fixedEstimate(1))
	if res := replicas[0].ProcessRequest(context.Background(), call()); res.Error != nil {
		t.Errorf("a call for all that is left was refused: %s", res.Error.Message)
	}
}
