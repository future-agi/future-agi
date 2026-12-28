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
// Callers that hold the same take turns. One that does not fit yet lets others pass, as
// long as it would not fit without them either.
type Room struct {
	spare int64 // what a caller that holds more than half leaves for the others
	last  int64 // that only a caller that holds nothing gets

	mu    sync.Mutex
	limit int64 // what all calls hold together, with the loan
	loan  loan
	used  int64
	held  map[string]int64 // by caller
	line  []*waiter        // the oldest first, those of a caller that was just served last

	shares map[*Share]struct{} // that hold something
	begun  int64               // the shares that have held something so far
}

// Share is what one call holds of a Room. It is not for concurrent use.
type Share struct {
	room   *Room
	caller string
	held   int64
	kept   bool  // see Keep
	number int64 // of the shares, in the order in which they got something
}

type waiter struct {
	share  *Share
	n      int64
	after  int64 // the number of the last share that got something before this wait
	served chan struct{}
}

// New returns a room of limit bytes. A caller gets more than half of it only as long as
// spare bytes stay free. A call must not ask for more than limit less spare.
func New(limit, spare int64) *Room {
	return &Room{limit: limit, spare: spare, held: make(map[string]int64), shares: make(map[*Share]struct{})}
}

// KeepLast keeps the last n bytes for callers that hold nothing. Then those that hold
// their parts for long do not shut out the others. A call must not ask for more than
// limit less n.
func (r *Room) KeepLast(n int64) *Room {
	r.last = n
	return r
}

// Borrow lets the calls that find no room use memory of lender, in parts of part bytes,
// when the next one would fit without the shares that have ended their work (Keep). Those
// can stay for long. Call it before the first share.
func (r *Room) Borrow(lender Lender, part int64) *Room {
	r.loan = loan{from: lender, part: part}
	lender.Notify(func() {
		r.mu.Lock()
		defer r.mu.Unlock()
		r.serve()
	})
	return r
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
	w.after = r.begun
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

// Keep gives back all but n bytes. The work of the call has ended, and it asks for no more.
func (s *Share) Keep(n int64) {
	r := s.room
	r.mu.Lock()
	defer r.mu.Unlock()
	s.kept = true
	r.add(s, min(n-s.held, 0))
	r.serve()
}

// Close gives back all that the share holds.
func (s *Share) Close() { s.Keep(0) }

func (r *Room) add(s *Share, n int64) {
	if s.held == 0 && n > 0 {
		r.begun++
		s.number = r.begun
		r.shares[s] = struct{}{}
	}
	if s.held += n; s.held == 0 {
		delete(r.shares, s)
	}
	r.used += n
	if r.held[s.caller] += n; r.held[s.caller] == 0 {
		delete(r.held, s.caller)
	}
}

// fits reports whether caller can have n bytes more.
func (r *Room) fits(caller string, n int64) bool { return r.left(caller, n) >= 0 }

// left is what is free for others when caller has n bytes more.
func (r *Room) left(caller string, n int64) int64 {
	left := r.limit - r.used - n
	if r.held[caller]+n > r.limit/2 {
		left -= r.spare
	}
	if r.held[caller] > 0 {
		left -= r.last
	}
	return left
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

// fitting is the call in line that gets its bytes now. It is next, or when next does not
// fit, another one that does. No call passes when next would fit without those that have
// passed it: they end, and so next is served.
func (r *Room) fitting() *waiter {
	next := r.next()
	if next == nil || r.fits(next.share.caller, next.n) {
		return next
	}
	left := r.left(next.share.caller, next.n)
	for s := range r.shares {
		if s.number > next.after {
			left += s.held
		}
	}
	if left >= 0 {
		return nil
	}
	var other *waiter
	for _, w := range r.line {
		if r.fits(w.share.caller, w.n) && (other == nil || r.held[w.share.caller] < r.held[other.share.caller]) {
			other = w
		}
	}
	return other
}

// serve gives the calls in line their bytes, as long as they fit, and borrows for them.
func (r *Room) serve() {
	r.limit -= r.loan.giveBack(r.limit-r.used, len(r.line) > 0)
	r.serveFitting()
	for r.keptHoldUp() {
		more := r.loan.take()
		if more == 0 {
			return
		}
		r.limit += more
		r.serveFitting()
	}
}

// keptHoldUp reports whether the next call in line would fit without the shares that have
// ended their work and those that have passed it.
func (r *Room) keptHoldUp() bool {
	next := r.next()
	if next == nil {
		return false
	}
	left, kept := r.left(next.share.caller, next.n), false
	for s := range r.shares {
		if s.kept || s.number > next.after {
			left += s.held
			kept = kept || s.kept
		}
	}
	return kept && left >= 0
}

// serveFitting gives the calls in line their bytes, as long as they fit. The other calls
// of a caller that is served go to the end of the line.
func (r *Room) serveFitting() {
	for w := r.fitting(); w != nil; w = r.fitting() {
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
