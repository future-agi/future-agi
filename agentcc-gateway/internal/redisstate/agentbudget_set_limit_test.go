package redisstate

import (
	"slices"
	"testing"
	"time"
)

// Until a hold is admitted, the limit of a scope is one key that lives an hour at
// most. The first admitted hold makes it the scope's limit.
func TestAgentBudgetSetLimit(t *testing.T) {
	s, rdb, prefix := agentBudgetTestStore(t)
	set := func(scope string, micros, want int64) {
		t.Helper()
		st, err := s.SetLimit(bg, abOrg, scope, micros, 24*time.Hour)
		if err != nil || st.LimitMicros != want {
			t.Fatalf("SetLimit(%d) on %s: %+v, %v, want limit %d", micros, scope, st, err, want)
		}
	}
	base := prefix + "abud:{" + abOrg + "}:"
	wantKeys := func(scope string, want ...string) {
		t.Helper()
		got := rdb.Keys(bg, base+scope+":*").Val()
		for i := range want {
			want[i] = base + scope + ":" + want[i]
		}
		slices.Sort(got)
		if !slices.Equal(got, want) {
			t.Errorf("keys %v, want %v", got, want)
		}
	}
	open := base + abScope + ":limit:open"
	wantLife := func(most time.Duration) {
		t.Helper()
		if ttl := rdb.TTL(bg, open).Val(); ttl <= most-time.Minute || ttl > most {
			t.Errorf("the open limit lives %v, want %v", ttl, most)
		}
	}
	reserve := func(micros, limit int64, status string, want int64) {
		t.Helper()
		st, err := s.Reserve(bg, abOrg, abScope, "a", micros, limit, time.Minute, 24*time.Hour)
		if err != nil || st.Status != status || st.LimitMicros != want {
			t.Fatalf("Reserve(%d, limit %d): %+v, %v, want %s in %d", micros, limit, st, err, status, want)
		}
	}
	set(abScope, 5_000, 5_000)
	set(abScope, 80_000, 80_000)
	set(abScope, 20_000, 20_000)
	wantLife(time.Hour)
	// A refused hold leaves the limit open. Only one that sends a limit renews it.
	rdb.Expire(bg, open, 10*time.Minute)
	reserve(30_000, AgentBudgetNoLimit, AgentBudgetExhausted, 20_000)
	wantLife(10 * time.Minute)
	reserve(30_000, 25_000, AgentBudgetExhausted, 25_000)
	wantLife(time.Hour)
	wantKeys(abScope, "limit:open")
	if _, err := s.SetLimit(bg, abOrg, abScope, 25_000, 5*time.Minute); err != nil {
		t.Fatal(err)
	}
	wantLife(5 * time.Minute)
	// An admitted one closes it.
	reserve(30_000, 40_000, AgentBudgetOK, 40_000)
	set(abScope, 90_000, 40_000)
	wantKeys(abScope, "held", "holdexp", "holds", "limit")
	if ttl := rdb.TTL(bg, base+abScope+":limit").Val(); ttl <= 23*time.Hour {
		t.Errorf("the limit lives %v, want as long as the scope", ttl)
	}
}

// A gateway of the version before, which knows no open limit, admits a call: the limit
// that it writes is the one of the scope, and nothing replaces it.
func TestAnOpenAgentBudgetEndsWithALimitOfAnOlderGateway(t *testing.T) {
	s, rdb, prefix := agentBudgetTestStore(t)
	if _, err := s.SetLimit(bg, abOrg, abScope, 90_000, abTTL); err != nil {
		t.Fatal(err)
	}
	rdb.Set(bg, prefix+"abud:{"+abOrg+"}:"+abScope+":limit", 20_000, abTTL)
	if st, err := s.SetLimit(bg, abOrg, abScope, 80_000, abTTL); err != nil || st.LimitMicros != 20_000 {
		t.Errorf("SetLimit: %+v, %v, want the limit 20000", st, err)
	}
	if st, err := s.Peek(bg, abOrg, abScope); err != nil || st.LimitMicros != 20_000 || st.Open {
		t.Errorf("Peek: %+v, %v, want the limit 20000, not open", st, err)
	}
	if st := mustReserve(t, s, abScope, "a", 30_000, 80_000); st.Status != AgentBudgetExhausted || st.LimitMicros != 20_000 {
		t.Errorf("Reserve: %+v, want exhausted in 20000", st)
	}
}

// A strict run does not take over the open limit of a refused call, and keeps its own.
func TestAStrictAgentBudgetIgnoresAnOpenLimit(t *testing.T) {
	s, _, _ := agentBudgetTestStore(t)
	for scope, sent := range map[string]int64{"limited": 50_000, "unlimited": AgentBudgetNoLimit} {
		if _, err := s.SetLimit(bg, abOrg, scope, 5_000, abTTL); err != nil {
			t.Fatal(err)
		}
		st, err := s.ReserveStrict(bg, abOrg, scope, "n", 10_000, sent, time.Minute, abTTL)
		if err != nil || st.Status != AgentBudgetOK || st.LimitMicros != sent {
			t.Fatalf("%s: %+v, %v, want ok in its own limit %d", scope, st, err, sent)
		}
		if st, err := s.SetLimit(bg, abOrg, scope, 1, abTTL); err != nil || st.LimitMicros != sent {
			t.Errorf("%s: SetLimit %+v, %v, want the limit %d of the strict run", scope, st, err, sent)
		}
	}
}
