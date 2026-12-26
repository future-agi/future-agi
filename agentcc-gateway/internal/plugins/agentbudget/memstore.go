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
	Reserve(ctx context.Context, org, scope, holdID string, micros, limitMicros int64, holdTTL, scopeTTL time.Duration) (redisstate.AgentBudgetState, error)
	Settle(ctx context.Context, org, scope, holdID string, micros int64, scopeTTL time.Duration) (redisstate.AgentBudgetState, error)
	SettleLate(ctx context.Context, id, org, scope, holdID string, micros int64, scopeTTL time.Duration) (redisstate.AgentBudgetState, error)
	Void(ctx context.Context, org, scope, holdID string, scopeTTL time.Duration) (redisstate.AgentBudgetState, error)
	Peek(ctx context.Context, org, scope string) (redisstate.AgentBudgetState, error)
}

// memStore is the run-budget scope store of one gateway process, for a
// gateway with no Redis configured: the same limit, spent and held counters
// and the same RESERVE, SETTLE and VOID rules as the Redis scripts, counted
// per process.
type memStore struct {
	mu     sync.Mutex
	now    func() time.Time
	scopes map[string]*memScope
}

type memScope struct {
	limit, spent, held int64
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
// starts over, as an expired Redis key does.
func (m *memStore) scope(org, scope string, ttl time.Duration) *memScope {
	now := m.now()
	for k, s := range m.scopes {
		if now.After(s.expires) {
			delete(m.scopes, k)
		}
	}
	key := org + "\x00" + scope
	s := m.scopes[key]
	if s == nil {
		s = &memScope{limit: redisstate.AgentBudgetNoLimit, holds: map[string]memHold{}}
		m.scopes[key] = s
	}
	s.expires = now.Add(ttl)
	return s
}

func (s *memScope) release(id string) {
	if h, ok := s.holds[id]; ok {
		s.held -= h.micros
		delete(s.holds, id)
	}
}

func (s *memScope) state(status string) redisstate.AgentBudgetState {
	return redisstate.AgentBudgetState{Status: status, LimitMicros: s.limit, SpentMicros: s.spent, HeldMicros: s.held}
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
	if limitMicros >= 0 && (s.limit < 0 || limitMicros < s.limit) {
		s.limit = limitMicros
	}
	if h, ok := s.holds[holdID]; ok {
		h.expires = now.Add(holdTTL)
		s.holds[holdID] = h
		return s.state(redisstate.AgentBudgetOK), nil
	}
	if s.limit >= 0 {
		if left := s.limit - s.spent; left <= 0 || left-s.held < micros {
			return s.state(redisstate.AgentBudgetExhausted), nil
		}
	}
	if micros > 0 {
		s.holds[holdID] = memHold{micros: micros, expires: now.Add(holdTTL)}
		s.held += micros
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
