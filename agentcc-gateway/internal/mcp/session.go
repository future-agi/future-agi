package mcp

import (
	"crypto/rand"
	"encoding/hex"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// StoreError reports a shared MCP session-store backend failure without naming
// Redis keys, session IDs, or raw backend error text.
type StoreError struct {
	Op          string
	CircuitOpen bool
}

func (e *StoreError) Error() string {
	if e.CircuitOpen {
		return "mcp session store " + e.Op + ": redis unavailable (circuit open)"
	}
	return "mcp session store " + e.Op + ": redis operation failed"
}

// Session represents an active MCP client session.
type Session struct {
	ID           string
	ClientInfo   Implementation
	Capabilities ClientCapabilities
	CreatedAt    time.Time
	lastUsed     atomic.Int64 // unix nano for lock-free update
}

// Touch updates the session's last-used timestamp.
func (s *Session) Touch() {
	s.lastUsed.Store(time.Now().UnixNano())
}

// IdleSince returns the duration since the session was last used.
func (s *Session) IdleSince() time.Duration {
	last := s.lastUsed.Load()
	if last == 0 {
		return time.Since(s.CreatedAt)
	}
	return time.Since(time.Unix(0, last))
}

// SessionManager tracks active MCP sessions in process memory or Redis.
type SessionManager struct {
	sessions  sync.Map // session ID → *Session
	ttl       time.Duration
	stopCh    chan struct{}
	closeOnce sync.Once
	redis     *redisSessionBackend
}

// NewSessionManager creates an in-memory session manager with a cleanup goroutine.
func NewSessionManager(ttl time.Duration) *SessionManager {
	if ttl <= 0 {
		ttl = 30 * time.Minute
	}
	sm := &SessionManager{
		ttl:    ttl,
		stopCh: make(chan struct{}),
	}
	go sm.reaper()
	return sm
}

// NewRedisSessionManager creates a Redis-backed session manager shared across replicas.
func NewRedisSessionManager(client *redisstate.Client, prefix string, ttl time.Duration) *SessionManager {
	if ttl <= 0 {
		ttl = 30 * time.Minute
	}
	return &SessionManager{
		ttl:    ttl,
		stopCh: make(chan struct{}),
		redis:  newRedisSessionBackend(client, prefix, ttl),
	}
}

// Shared reports whether sessions are persisted in Redis rather than local memory.
func (sm *SessionManager) Shared() bool {
	return sm.redis != nil
}

// Create creates a new session and returns it.
func (sm *SessionManager) Create(clientInfo Implementation, caps ClientCapabilities) *Session {
	s, _ := sm.CreateErr(clientInfo, caps)
	return s
}

// CreateErr creates a new session and returns it or a *StoreError on backend failure.
func (sm *SessionManager) CreateErr(clientInfo Implementation, caps ClientCapabilities) (*Session, error) {
	now := time.Now()
	s := &Session{
		ID:           generateSessionID(),
		ClientInfo:   clientInfo,
		Capabilities: caps,
		CreatedAt:    now,
	}
	s.lastUsed.Store(now.UnixNano())
	if sm.redis != nil {
		if err := sm.redis.create(s); err != nil {
			return nil, err
		}
		return s, nil
	}
	sm.sessions.Store(s.ID, s)
	return s, nil
}

// Get retrieves a session by ID, returns nil if not found or expired.
func (sm *SessionManager) Get(id string) *Session {
	s, _ := sm.GetErr(id)
	return s
}

// GetErr retrieves a session by ID and refreshes its sliding TTL, returning a
// *StoreError on backend failure.
func (sm *SessionManager) GetErr(id string) (*Session, error) {
	if sm.redis != nil {
		return sm.redis.get(id)
	}
	v, ok := sm.sessions.Load(id)
	if !ok {
		return nil, nil
	}
	s := v.(*Session)
	if s.IdleSince() > sm.ttl {
		sm.sessions.Delete(id)
		return nil, nil
	}
	s.Touch()
	return s, nil
}

// TouchErr extends an active session's idle expiry across replicas.
func (sm *SessionManager) TouchErr(id string) error {
	if sm.redis != nil {
		return sm.redis.touch(id)
	}
	if v, ok := sm.sessions.Load(id); ok {
		v.(*Session).Touch()
	}
	return nil
}

// Delete removes a session.
func (sm *SessionManager) Delete(id string) {
	_ = sm.DeleteErr(id)
}

// DeleteErr removes a session, returning a *StoreError on backend failure.
func (sm *SessionManager) DeleteErr(id string) error {
	if sm.redis != nil {
		return sm.redis.delete(id)
	}
	sm.sessions.Delete(id)
	return nil
}

// Count returns the number of active sessions.
func (sm *SessionManager) Count() int {
	n, _ := sm.CountErr()
	return n
}

// CountErr returns the number of active sessions or a *StoreError on backend failure.
func (sm *SessionManager) CountErr() (int, error) {
	if sm.redis != nil {
		return sm.redis.count()
	}
	count := 0
	sm.sessions.Range(func(_, _ interface{}) bool {
		count++
		return true
	})
	return count, nil
}

// Close stops the reaper goroutine. Idempotent.
func (sm *SessionManager) Close() {
	sm.closeOnce.Do(func() {
		close(sm.stopCh)
	})
}

// reaper periodically removes expired sessions.
func (sm *SessionManager) reaper() {
	ticker := time.NewTicker(60 * time.Second)
	defer ticker.Stop()

	for {
		select {
		case <-sm.stopCh:
			return
		case <-ticker.C:
			sm.sessions.Range(func(key, value interface{}) bool {
				s := value.(*Session)
				if s.IdleSince() > sm.ttl {
					sm.sessions.Delete(key)
				}
				return true
			})
		}
	}
}

func generateSessionID() string {
	b := make([]byte, 16)
	if _, err := rand.Read(b); err != nil {
		panic("crypto/rand.Read failed: " + err.Error())
	}
	return hex.EncodeToString(b)
}
