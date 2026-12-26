// Package room bounds the memory of calls that learn only step by step how much
// they need, such as the size of a download.
package room

import (
	"context"
	"slices"
	"sync"
)

// Room is memory that calls share. A call holds a part of it as a Share. It never
// waits while it holds something, so calls do not wait for each other in a circle.
// The calls that wait are in one line, in which the caller that holds the least is next.
// Callers that hold the same take turns.
type Room struct {
	limit int64 // what all calls hold together
	spare int64 // what a caller that holds more than half leaves for the others

	mu   sync.Mutex
	used int64
	held map[string]int64 // by caller
	line []*waiter        // the oldest first, those of a caller that was just served last
}

// Share is what one call holds of a Room. It is not for concurrent use.
type Share struct {
	room   *Room
	caller string
	held   int64
}

type waiter struct {
	share  *Share
	n      int64
	served chan struct{}
}

// New returns a room of limit bytes. A caller gets more than half of it only as long as
// spare bytes stay free. A call must not ask for more than limit less spare.
func New(limit, spare int64) *Room {
	return &Room{limit: limit, spare: spare, held: make(map[string]int64)}
}

// Share is the empty share of a call of caller. Close gives back what it holds.
func (r *Room) Share(caller string) *Share {
	return &Share{room: r, caller: caller}
}

// Held is what the share holds.
func (s *Share) Held() int64 { return s.held }

// Grow makes the share hold n bytes, and reports whether they fit. It does not wait. A
// share that holds nothing yet does not go before those in line.
func (s *Share) Grow(n int64) bool {
	r := s.room
	r.mu.Lock()
	defer r.mu.Unlock()
	if n <= s.held {
		return true
	}
	if s.held == 0 {
		if next := r.next(); next != nil && r.held[next.share.caller] <= r.held[s.caller] {
			return false
		}
	}
	if !r.fits(s.caller, n-s.held) {
		return false
	}
	r.add(s, n-s.held)
	r.serve() // another caller can be next now
	return true
}

// Wait gives back what the share holds and waits until it holds n bytes, or until ctx
// ends. The call must have let go of what it had in the share.
func (s *Share) Wait(ctx context.Context, n int64) error {
	r := s.room
	w := &waiter{share: s, n: n, served: make(chan struct{})}
	r.mu.Lock()
	r.add(s, -s.held)
	r.line = append(r.line, w)
	r.serve()
	r.mu.Unlock()

	select {
	case <-w.served:
		return nil
	case <-ctx.Done():
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if i := slices.Index(r.line, w); i >= 0 {
		r.line = slices.Delete(r.line, i, i+1)
	} else {
		r.add(s, -s.held)
	}
	r.serve()
	return ctx.Err()
}

// Keep gives back all but n bytes.
func (s *Share) Keep(n int64) {
	r := s.room
	r.mu.Lock()
	defer r.mu.Unlock()
	if n < s.held {
		r.add(s, n-s.held)
		r.serve()
	}
}

// Close gives back all that the share holds.
func (s *Share) Close() { s.Keep(0) }

func (r *Room) add(s *Share, n int64) {
	s.held += n
	r.used += n
	if r.held[s.caller] += n; r.held[s.caller] == 0 {
		delete(r.held, s.caller)
	}
}

// fits reports whether caller can have n bytes more.
func (r *Room) fits(caller string, n int64) bool {
	free := r.limit - r.used - n
	if r.held[caller]+n > r.limit/2 {
		free -= r.spare
	}
	return free >= 0
}

// next is the call in line whose caller holds the least, nil when none waits.
func (r *Room) next() *waiter {
	var next *waiter
	for _, w := range r.line {
		if next == nil || r.held[w.share.caller] < r.held[next.share.caller] {
			next = w
		}
	}
	return next
}

// serve gives the calls in line their bytes, as long as they fit. The other calls of a
// caller that is served go to the end of the line.
func (r *Room) serve() {
	for w := r.next(); w != nil && r.fits(w.share.caller, w.n); w = r.next() {
		var others, own []*waiter
		for _, o := range r.line {
			if o.share.caller != w.share.caller {
				others = append(others, o)
			} else if o != w {
				own = append(own, o)
			}
		}
		r.line = append(others, own...)
		r.add(w.share, w.n)
		close(w.served)
	}
}
