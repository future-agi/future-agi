package agentbudget

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// Without Redis, too, a budget under which no call was let through lives an hour from the
// last call that sent one, and the run of a served call as long as before.
func TestAnOpenBudgetInMemoryEndsAfterAnHour(t *testing.T) {
	m, now := newMemStore(), time.Now()
	m.now = func() time.Time { return now }
	const day = 24 * time.Hour
	set := func(scope string) {
		t.Helper()
		if _, err := m.SetLimit(bg, testOrg, scope, 5_000, day); err != nil {
			t.Fatal(err)
		}
	}
	reserve := func(scope string, micros, limit int64) string {
		t.Helper()
		st, err := m.Reserve(bg, testOrg, scope, "hold", micros, limit, time.Minute, day)
		if err != nil {
			t.Fatal(err)
		}
		return st.Status
	}
	limit := func(scope string) int64 {
		st, _ := m.Peek(bg, testOrg, scope)
		return st.LimitMicros
	}
	set("open")
	set("served")
	if st := reserve("served", 1_000, redisstate.AgentBudgetNoLimit); st != redisstate.AgentBudgetOK {
		t.Fatal(st)
	}
	now = now.Add(50 * time.Minute)
	set("open")
	now = now.Add(50 * time.Minute)
	if st := reserve("open", 9_000, redisstate.AgentBudgetNoLimit); st != redisstate.AgentBudgetExhausted {
		t.Errorf("50 minutes after the last budget: %s, want exhausted", st)
	}
	now = now.Add(20 * time.Minute) // the refused call sent no budget and renews nothing
	if open, served := limit("open"), limit("served"); open != redisstate.AgentBudgetNoLimit || served != 5_000 {
		t.Errorf("limits: open %d, served %d, want none and 5000", open, served)
	}
	if st := reserve("open", 9_000, redisstate.AgentBudgetNoLimit); st != redisstate.AgentBudgetOK {
		t.Errorf("after the hour: %s, want ok", st)
	}
}

// A run that has expired starts over at once, and leaves the memory within a minute.
func TestAnExpiredRunLeavesTheMemory(t *testing.T) {
	m, now := newMemStore(), time.Now()
	m.now = func() time.Time { return now }
	set := func(scope string, ttl time.Duration) {
		t.Helper()
		if _, err := m.SetLimit(bg, testOrg, scope, 5_000, ttl); err != nil {
			t.Fatal(err)
		}
	}
	set("again", 10*time.Second)
	set("gone", 10*time.Second)
	set("stays", time.Hour)
	now = now.Add(20 * time.Second)
	st, err := m.Reserve(bg, testOrg, "again", "hold", 9_000, redisstate.AgentBudgetNoLimit, time.Minute, time.Hour)
	if err != nil || st.Status != redisstate.AgentBudgetOK || st.HasLimit() {
		t.Errorf("%+v, %v, want ok without the expired limit", st, err)
	}
	now = now.Add(time.Minute)
	set("stays", time.Hour)
	if len(m.scopes) != 2 {
		t.Errorf("%d runs in memory, want 2 without the expired one", len(m.scopes))
	}
}
