package redisstate

import (
	"testing"
	"time"
)

// A call that waits for its cost keeps its hold for longer than it was placed for: a
// full budget does not refuse that, and the amount stays the same.
func TestBudgetExtendHold(t *testing.T) {
	runs, rdb, prefix := agentBudgetTestStore(t)
	s := NewBudgetStore(runs.client, prefix)
	reserve := func(id string, usd float64, ttl time.Duration) bool {
		t.Helper()
		_, allowed, ok := s.ReserveHold("org", "org", "", "monthly", "m", id, usd, 10, 10, ttl, false)
		if !ok {
			t.Fatal("the store did not answer")
		}
		return allowed
	}
	extend := func(id string, ttl time.Duration, want bool) {
		t.Helper()
		if held, ok := s.ExtendHold("org", "org", "", "monthly", id, ttl); held != want || !ok {
			t.Fatalf("extend %s: held %v, ok %v, want held %v", id, held, ok, want)
		}
	}
	if !reserve("waits", 6, 300*time.Millisecond) || !reserve("ends", 4, 300*time.Millisecond) {
		t.Fatal("the holds do not fit")
	}
	extend("waits", 30*time.Minute, true)
	extend("waits", time.Millisecond, true) // never shorter
	time.Sleep(400 * time.Millisecond)
	if reserve("next", 5, time.Minute) {
		t.Error("the extended hold does not count any more")
	}
	if !reserve("next", 4, time.Minute) {
		t.Error("the hold that was not extended still counts, or the extended one grew")
	}
	extend("ends", time.Minute, false)
	extend("never", time.Minute, false)
	_, holds, holdexp, held := s.holdKeys("org", "org", "", "monthly")
	for _, k := range []string{holds, holdexp, held} {
		if ttl := rdb.TTL(bg, k).Val(); ttl < 59*time.Minute {
			t.Errorf("%s lives for %s, less than the hold", k, ttl)
		}
	}
	s.ReleaseHold("org", "org", "", "monthly", "m", "waits")
	s.ReleaseHold("org", "org", "", "monthly", "m", "next")
	if got := rdb.HGetAll(bg, held).Val(); got["total"] != "0" || got["model:m"] != "0" {
		t.Errorf("held %v after every release, want nothing", got)
	}
	down := NewBudgetStore(nil, prefix)
	if held, ok := down.ExtendHold("org", "org", "", "monthly", "waits", time.Minute); held || ok {
		t.Errorf("without a store: held %v, ok %v", held, ok)
	}
}

func TestAgentBudgetExtend(t *testing.T) {
	s, rdb, _ := agentBudgetTestStore(t)
	now := time.Now()
	s.now = func() time.Time { return now }
	extend := func(id string, ttl time.Duration, want bool) {
		t.Helper()
		if held, err := s.Extend(bg, abOrg, abScope, id, ttl, abTTL); held != want || err != nil {
			t.Fatalf("extend %s: %v (%v), want %v", id, held, err, want)
		}
	}
	mustReserve(t, s, abScope, "waits", 60, 100)
	mustReserve(t, s, abScope, "ends", 40, 100)
	if err := s.Stop(bg, abOrg, abScope, "test", time.Second); err != nil {
		t.Fatal(err)
	}
	extend("waits", 2*time.Hour, true)
	extend("waits", time.Second, true) // never shorter
	for _, k := range s.keys(abOrg, abScope)[3:5] {
		if ttl := rdb.TTL(bg, k).Val(); ttl < 119*time.Minute {
			t.Errorf("%s lives for %s, less than the hold", k, ttl)
		}
	}
	rdb.Del(bg, s.keys(abOrg, abScope)[5])
	now = now.Add(abHold + time.Minute)
	if st := mustReserve(t, s, abScope, "next", 41, 100); st.Status != AgentBudgetExhausted || st.HeldMicros != 60 {
		t.Errorf("after the first hold time: %+v, want 60 held and no room for 41", st)
	}
	extend("ends", time.Hour, false)
	extend("never", time.Hour, false)
	if st, err := s.Settle(bg, abOrg, abScope, "waits", 25, abTTL); err != nil || st.HeldMicros != 0 || st.SpentMicros != 25 {
		t.Errorf("settled: %+v (%v), want 25 spent and nothing held", st, err)
	}
	extend("waits", time.Hour, false)
	if _, err := s.Extend(bg, abOrg, "", "waits", time.Hour, abTTL); err == nil {
		t.Error("a scope without a name is accepted")
	}
}
