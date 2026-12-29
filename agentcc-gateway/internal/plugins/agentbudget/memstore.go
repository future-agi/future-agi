package agentbudget

import (
	"context"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// scopeStore is what Scopes needs of a run-budget scope store: the Redis
// store, or memStore on a gateway configured without Redis.
type scopeStore interface {
	SetLimit(ctx context.Context, org, scope string, limitMicros int64, scopeTTL time.Duration) (redisstate.AgentBudgetState, error)
	Reserve(ctx context.Context, org, scope, holdID string, micros, limitMicros int64, holdTTL, scopeTTL time.Duration) (redisstate.AgentBudgetState, error)
	Settle(ctx context.Context, org, scope, holdID string, micros int64, scopeTTL time.Duration) (redisstate.AgentBudgetState, error)
	SettleLate(ctx context.Context, id, org, scope, holdID string, micros int64, scopeTTL time.Duration) (redisstate.AgentBudgetState, error)
	Void(ctx context.Context, org, scope, holdID string, scopeTTL time.Duration) (redisstate.AgentBudgetState, error)
	Peek(ctx context.Context, org, scope string) (redisstate.AgentBudgetState, error)
}

// memStore is the run-budget scope store of one gateway process, for a
// gateway with no Redis configured: the same limit, spent and held counters
// and the same SETLIMIT, RESERVE, SETTLE and VOID rules as the Redis scripts, counted
// per process.
type memStore struct {
	mu     sync.Mutex
	now    func() time.Time
	scopes map[string]*memScope
	swept  time.Time
}

type memScope struct {
	limit, spent, held int64
	open               int64 // the limit under which no call was admitted yet, while there is no other
	holds              map[string]memHold
	expires            time.Time
}

type memHold struct {
	micros  int64
	expires time.Time
}

func newMemStore() *memStore {
	return &memStore{now: time.Now, scopes: map[string]*memScope{}}
}

// scope returns the live scope for org and scope, creating it; an expired one
// starts over, as an expired Redis key does. The others that expired leave the
// memory once a minute: to look at all of them takes milliseconds when they are many.
func (m *memStore) scope(org, scope string, ttl time.Duration) *memScope {
	now := m.now()
	if now.Sub(m.swept) >= time.Minute {
		m.swept = now
		for k, s := range m.scopes {
			if now.After(s.expires) {
				delete(m.scopes, k)
			}
		}
	}
	key := org + "\x00" + scope
	s := m.scopes[key]
	if s == nil || now.After(s.expires) {
		s = &memScope{limit: redisstate.AgentBudgetNoLimit, open: redisstate.AgentBudgetNoLimit, holds: map[string]memHold{}}
		m.scopes[key] = s
	}
	if s.open < 0 {
		s.expires = now.Add(ttl)
	}
	return s
}

// keep makes limit the open one, for an hour at most.
func (s *memScope) keep(limit int64, now time.Time, ttl time.Duration) {
	s.open, s.expires = limit, now.Add(min(ttl, time.Hour))
}

func (s *memScope) release(id string) {
	if h, ok := s.holds[id]; ok {
		s.held -= h.micros
		delete(s.holds, id)
	}
}

func (s *memScope) state(status string) redisstate.AgentBudgetState {
	return redisstate.AgentBudgetState{Status: status, LimitMicros: max(s.limit, s.open), Open: s.open >= 0, SpentMicros: s.spent, HeldMicros: s.held}
}

func (m *memStore) SetLimit(_ context.Context, org, scope string, limitMicros int64, scopeTTL time.Duration) (redisstate.AgentBudgetState, error) {
	if org == "" || scope == "" {
		return redisstate.AgentBudgetState{}, redisstate.ErrAgentBudgetUnavailable
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	s := m.scope(org, scope, scopeTTL)
	if s.limit < 0 {
		s.keep(max(limitMicros, 0), m.now(), scopeTTL)
	}
	return s.state(redisstate.AgentBudgetOK), nil
}

func (m *memStore) Reserve(_ context.Context, org, scope, holdID string, micros, limitMicros int64, holdTTL, scopeTTL time.Duration) (redisstate.AgentBudgetState, error) {
	if holdID == "" || org == "" || scope == "" {
		return redisstate.AgentBudgetState{}, redisstate.ErrAgentBudgetUnavailable
	}
	micros = max(micros, 0)
	m.mu.Lock()
	defer m.mu.Unlock()
	s := m.scope(org, scope, scopeTTL)
	now := m.now()
	for id, h := range s.holds {
		if now.After(h.expires) {
			s.release(id)
		}
	}
	if s.limit < 0 && limitMicros >= 0 {
		s.keep(limitMicros, now, scopeTTL)
	} else if limitMicros >= 0 && limitMicros < s.limit {
		s.limit = limitMicros
	}
	if h, ok := s.holds[holdID]; ok {
		h.expires = now.Add(holdTTL)
		s.holds[holdID] = h
		return s.state(redisstate.AgentBudgetOK), nil
	}
	if limit := max(s.limit, s.open); limit >= 0 {
		if left := limit - s.spent; left <= 0 || left-s.held < micros {
			return s.state(redisstate.AgentBudgetExhausted), nil
		}
	}
	if micros > 0 {
		s.holds[holdID] = memHold{micros: micros, expires: now.Add(holdTTL)}
		s.held += micros
	}
	if s.open >= 0 {
		s.limit, s.open, s.expires = s.open, redisstate.AgentBudgetNoLimit, now.Add(scopeTTL)
	}
	return s.state(redisstate.AgentBudgetOK), nil
}

// SettleLate implements scopeStore. Without Redis no call waits for its cost.
func (m *memStore) SettleLate(ctx context.Context, _, org, scope, holdID string, micros int64, scopeTTL time.Duration) (redisstate.AgentBudgetState, error) {
	return m.Settle(ctx, org, scope, holdID, micros, scopeTTL)
}

func (m *memStore) Settle(_ context.Context, org, scope, holdID string, micros int64, scopeTTL time.Duration) (redisstate.AgentBudgetState, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	s := m.scope(org, scope, scopeTTL)
	s.release(holdID)
	s.spent += max(micros, 0)
	return s.state(redisstate.AgentBudgetOK), nil
}

func (m *memStore) Void(ctx context.Context, org, scope, holdID string, scopeTTL time.Duration) (redisstate.AgentBudgetState, error) {
	return m.Settle(ctx, org, scope, holdID, 0, scopeTTL)
}

func (m *memStore) Peek(_ context.Context, org, scope string) (redisstate.AgentBudgetState, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if s := m.scopes[org+"\x00"+scope]; s != nil && !m.now().After(s.expires) {
		st := s.state("")
		return st, nil
	}
	return redisstate.AgentBudgetState{LimitMicros: redisstate.AgentBudgetNoLimit}, nil
}
