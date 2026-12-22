package alerting

import (
	"context"
	"log/slog"
	"runtime/debug"
	"sync"
	"sync/atomic"
	"time"
)

const (
	// maxPending bounds the alerts being sent at one time.
	maxPending = 256
	// maxPendingPerOwner is one owner's share of maxPending, so an owner whose
	// channel is slow drops its own alerts, not everyone's.
	maxPendingPerOwner = 16
	// dropLogInterval is how often one owner's dropped alerts are logged.
	dropLogInterval = time.Minute
)

// Sender sends alerts in the background, so the request that fires a rule does
// not wait for the rule's channels. It never blocks: an alert past the limits
// above, or after Close, is dropped, counted and logged. Each alert has a
// goroutine of its own, so a slow channel holds up no other one.
type Sender struct {
	mu      sync.Mutex
	owners  map[string]*ownerQueue
	pending int
	closed  bool
	idle    chan struct{} // closed when Close finds nothing pending, or the last send ends after it
	dropped atomic.Int64
}

// ownerQueue is one owner's alerts: the org the rules belong to, "" for the
// operator's own rules.
type ownerQueue struct {
	pending  int
	dropped  int // since loggedAt
	loggedAt time.Time
}

// NewSender returns a sender with nothing pending.
func NewSender() *Sender {
	return &Sender{owners: make(map[string]*ownerQueue), idle: make(chan struct{})}
}

// Send starts sending owner's deliveries and returns at once.
func (s *Sender) Send(owner string, deliveries []Delivery) {
	for _, d := range deliveries {
		if s.admit(owner, d) {
			go func() {
				defer s.done(owner)
				// The engine recovers a plugin's panic, but not one in here.
				defer func() {
					if r := recover(); r != nil {
						slog.Error("alert send panicked", "org_id", owner, "rule", d.Alert.Name,
							"channel", d.Channel, "panic", r, "stack", string(debug.Stack()))
					}
				}()
				d.Send()
			}()
		}
	}
}

func (s *Sender) admit(owner string, d Delivery) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	q := s.owners[owner]
	if q == nil {
		q = &ownerQueue{}
		s.owners[owner] = q
	}
	if !s.closed && s.pending < maxPending && q.pending < maxPendingPerOwner {
		s.pending++
		q.pending++
		return true
	}
	s.dropped.Add(1)
	q.dropped++
	if now := time.Now(); now.Sub(q.loggedAt) >= dropLogInterval {
		slog.Warn("alerts dropped: too many are being sent, or the gateway is stopping",
			"org_id", owner, "rule", d.Alert.Name, "channel", d.Channel,
			"dropped", q.dropped, "pending", q.pending, "pending_total", s.pending)
		q.dropped, q.loggedAt = 0, now
	}
	return false
}

func (s *Sender) done(owner string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.pending--
	q := s.owners[owner]
	q.pending--
	if q.pending == 0 && time.Since(q.loggedAt) >= dropLogInterval {
		delete(s.owners, owner)
	}
	if s.closed && s.pending == 0 {
		close(s.idle)
	}
}

// Close takes no more alerts and waits, until ctx ends, for the ones being
// sent. It returns how many had not ended by then. Call it once.
func (s *Sender) Close(ctx context.Context) (unsent int) {
	s.mu.Lock()
	s.closed = true
	if s.pending == 0 {
		s.mu.Unlock()
		return 0
	}
	s.mu.Unlock()
	select {
	case <-s.idle:
		return 0
	case <-ctx.Done():
		s.mu.Lock()
		defer s.mu.Unlock()
		return s.pending
	}
}

// Dropped returns the number of alerts dropped so far.
func (s *Sender) Dropped() int64 { return s.dropped.Load() }
