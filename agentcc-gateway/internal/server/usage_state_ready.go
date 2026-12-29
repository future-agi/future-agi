package server

import (
	"context"
	"time"
)

// SetUsageState makes /readyz read the platform's Redis with the usage pauses
// and limits (redis.quota_url). Every request of an organization is refused
// while it does not answer, so a replica that never reached it, for example
// with a wrong password, does not take the place of one that serves. Call
// before serving.
func (s *Server) SetUsageState(check func(context.Context) error) {
	s.usageState = check
}

// usageStateReady reads that Redis for one probe. hold: it has not answered
// since the start. degraded: it answered before and does not now. That is only
// reported, as for the gateway's own Redis: all replicas share it.
func (s *Server) usageStateReady(ctx context.Context) (hold, degraded bool) {
	if s.usageState == nil {
		return false, false
	}
	ctx, cancel := context.WithTimeout(ctx, 500*time.Millisecond)
	defer cancel()
	if s.usageState(ctx) == nil {
		s.usageStateRead.Store(true)
		return false, false
	}
	seen := s.usageStateRead.Load()
	return !seen, seen
}

// SetUsageStateMissing makes /readyz say that this gateway does not read the
// platform's usage pauses, while missing says so. The replica stays ready:
// every replica has the same settings. Call before serving.
func (s *Server) SetUsageStateMissing(missing func() bool) {
	s.usageStateMissing = missing
}

func (s *Server) addUsageState(body map[string]any, degraded bool) {
	switch {
	case degraded:
		body["usage_state"] = "degraded"
	case s.usageStateMissing != nil && s.usageStateMissing():
		body["usage_state"] = "not_found"
	}
}
