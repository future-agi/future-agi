// Package room bounds the memory of calls that learn only step by step how much
// they need, such as the size of a download.
package room

import (
	"context"
	"slices"
	"sync"
)

// Room is memory that calls share. A call takes it in steps through a Share, and
// waits when a step does not fit. The call that takes for the longest time can always
// get the most that one call may hold, so calls never wait for each other in a circle.
// Of the others, the caller that holds the least is next.
type Room struct {
	limit int64 // what all calls hold together
	whole int64 // the most that one call holds

	mu     sync.Mutex
	used   int64
	held   map[string]int64 // by caller
	taking []*Share         // that may take more, the oldest first
	line   []*step          // that wait, the oldest first
}

// Share is what one call holds of a Room. It is not for concurrent use.
type Share struct {
	room   *Room
	caller string
	held   int64
}

type step struct {
	share  *Share
	n      int64
	served chan struct{}
}

// New returns a room of limit bytes in which one call holds at most whole. The room
// has at least that much.
func New(limit, whole int64) *Room {
	return &Room{limit: max(limit, whole), whole: whole, held: make(map[string]int64)}
}

// Share is the empty share of a call of caller. Close gives back what it holds.
func (r *Room) Share(caller string) *Share {
	return &Share{room: r, caller: caller}
}

// Take adds n bytes to the share, up to the most that one call holds. It waits for
// them until ctx ends, and reports whether it waited.
func (s *Share) Take(ctx context.Context, n int64) (waited bool, err error) {
	r := s.room
	r.mu.Lock()
	n = min(n, r.whole-s.held)
	if n <= 0 {
		r.mu.Unlock()
		return false, nil
	}
	if !slices.Contains(r.taking, s) {
		r.taking = append(r.taking, s)
	}
	w := &step{share: s, n: n, served: make(chan struct{})}
	r.line = append(r.line, w)
	r.serve()
	waited = slices.Contains(r.line, w)
	r.mu.Unlock()
	if !waited {
		return false, nil
	}

	select {
	case <-w.served:
		return true, nil
	case <-ctx.Done():
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if i := slices.Index(r.line, w); i >= 0 {
		r.line = slices.Delete(r.line, i, i+1)
		r.serve()
	}
	return true, ctx.Err()
}

// Keep gives back all but n bytes. The share takes no more after it.
func (s *Share) Keep(n int64) {
	r := s.room
	r.mu.Lock()
	defer r.mu.Unlock()
	if i := slices.Index(r.taking, s); i >= 0 {
		r.taking = slices.Delete(r.taking, i, i+1)
	}
	r.add(s, min(n, s.held)-s.held)
	r.serve()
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

// serve gives the steps in line their bytes, as long as they fit.
func (r *Room) serve() {
	for len(r.line) > 0 {
		next := slices.IndexFunc(r.line, func(w *step) bool { return w.share == r.taking[0] })
		if next < 0 || !r.fits(r.line[next]) {
			next = 0
			for i, w := range r.line {
				if r.held[w.share.caller] < r.held[r.line[next].share.caller] {
					next = i
				}
			}
			if !r.fits(r.line[next]) {
				return
			}
		}
		w := r.line[next]
		r.line = slices.Delete(r.line, next, next+1)
		r.add(w.share, w.n)
		close(w.served)
	}
}

// fits reports whether the step fits beside what the oldest share can still need.
func (r *Room) fits(w *step) bool {
	kept := int64(0)
	if oldest := r.taking[0]; w.share != oldest {
		kept = r.whole - oldest.held
	}
	return r.used+w.n+kept <= r.limit
}
