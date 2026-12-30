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
	// maxPending bounds the sends running at one time: one for each channel an
	// alert goes to.
	maxPending = 256
	// maxPendingPerOwner is one owner's share of maxPending, so an owner whose
	// channel is slow drops its own alerts, not everyone's.
	maxPendingPerOwner = 16
	// maxPendingPerRule is one rule's share of maxPendingPerOwner, so a single
	// rule whose webhook hangs cannot take all of its owner's places and starve
	// the owner's other rules.
	maxPendingPerRule = maxPendingPerOwner / 2
	// dropLogInterval is how often one owner's dropped alerts are logged.
	dropLogInterval = time.Minute
)

// Sender sends alerts in the background, so the request that fires a rule does
// not wait for the rule's channels. It never blocks: an alert past the limits
// above, or after Close, is dropped, counted and logged. Each send has a
// goroutine of its own, so a slow channel holds up no other one.
type Sender struct {
	mu      sync.Mutex
	owners  map[string]*ownerSends
	pending int
	closed  bool
	idle    chan struct{} // closed when the last send ends after Close
	dropped atomic.Int64
	sent    atomic.Int64
	failed  atomic.Int64
}

// ownerSends is one owner's sends: the org the rules belong to, "" for the
// operator's own rules.
type ownerSends struct {
	pending  int
	rules    map[string]int
	dropped  int // alerts, since loggedAt
	loggedAt time.Time
}

// NewSender returns a sender with nothing pending.
func NewSender() *Sender {
	return &Sender{owners: make(map[string]*ownerSends), idle: make(chan struct{})}
}

// Evaluate checks m's rules, starts sending the alerts of those that fire and
// returns at once. An alert goes to all of its rule's channels or, past the
// limits, to none: then its cooldown does not start, and the next evaluation
// tries again.
func (s *Sender) Evaluate(owner string, m *Manager) { s.evaluate(owner, m, nil) }

// EvaluateQuiet is Evaluate for the rules that a window without a request
// meets. No request ends while such a rule comes true, so a timer calls this.
func (s *Sender) EvaluateQuiet(owner string, m *Manager) {
	s.evaluate(owner, m, func(*Rule) bool { return true })
}

// pauseWindows is how many windows a pause lasts before the request that ends it
// reports it. One window without a request is no sign on one of several
// gateways, which gets only its share of them.
const pauseWindows = 2

// EvaluatePause is EvaluateQuiet for a pause without any request that has just
// ended: it is called when the next request begins, before that is counted.
// Where no timer runs, nothing else reports the pause.
func (s *Sender) EvaluatePause(owner string, m *Manager, pause time.Duration) {
	s.evaluate(owner, m, func(r *Rule) bool { return pause >= pauseWindows*r.Window })
}

func (s *Sender) evaluate(owner string, m *Manager, paused func(*Rule) bool) {
	for _, d := range m.fire(paused, func(rule string, sends int) bool { return s.admit(owner, rule, sends) }) {
		go s.send(owner, d)
	}
}

// admit takes the places for one alert's sends, all or none. A limit does not
// hold back an alert when nothing counts against it yet, so a rule with more
// channels than the limit can still go out.
func (s *Sender) admit(owner, rule string, sends int) bool {
	if sends == 0 {
		return true
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	o := s.owners[owner]
	if o == nil {
		o = &ownerSends{rules: make(map[string]int)}
		s.owners[owner] = o
	}
	rulePending := o.rules[rule]
	fits := func(pending, limit int) bool { return pending == 0 || pending+sends <= limit }
	if !s.closed &&
		fits(s.pending, maxPending) &&
		fits(o.pending, maxPendingPerOwner) &&
		fits(rulePending, maxPendingPerRule) {
		s.pending += sends
		o.pending += sends
		o.rules[rule] = rulePending + sends
		return true
	}
	s.dropped.Add(1)
	o.dropped++
	if now := time.Now(); now.Sub(o.loggedAt) >= dropLogInterval {
		slog.Warn("alerts dropped: too many are being sent, or the gateway is stopping",
			"org_id", owner, "rule", rule, "dropped", o.dropped,
			"rule_pending", rulePending, "pending", o.pending, "pending_total", s.pending)
		o.dropped, o.loggedAt = 0, now
	}
	return false
}

func (s *Sender) send(owner string, d delivery) {
	defer s.done(owner, d.alert.Name)
	// The engine recovers a plugin's panic, but not one in here.
	defer func() {
		if r := recover(); r != nil {
			slog.Error("alert send panicked", "org_id", owner, "rule", d.alert.Name,
				"channel", d.name, "panic", r, "stack", string(debug.Stack()))
		}
	}()
	if err := d.channel.Send(d.alert); err != nil {
		s.failed.Add(1)
		slog.Warn("alert send failed", "org_id", owner, "channel", d.name, "rule", d.alert.Name, "error", err)
	} else {
		s.sent.Add(1)
	}
}

func (s *Sender) done(owner, rule string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.pending--
	o := s.owners[owner]
	o.pending--
	if o.rules[rule] <= 1 {
		delete(o.rules, rule)
	} else {
		o.rules[rule]--
	}
	if o.pending == 0 && time.Since(o.loggedAt) >= dropLogInterval {
		delete(s.owners, owner)
	}
	if s.closed && s.pending == 0 {
		close(s.idle)
	}
}

// Close takes no more alerts and waits, until ctx ends, for the sends that are
// running. It returns how many had not ended by then. Call it once.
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

// Dropped returns how many times an alert was dropped.
func (s *Sender) Dropped() int64 { return s.dropped.Load() }

// Sent returns the number of channel deliveries that completed successfully.
func (s *Sender) Sent() int64 { return s.sent.Load() }

// Failed returns the number of channel deliveries that returned an error.
func (s *Sender) Failed() int64 { return s.failed.Load() }
