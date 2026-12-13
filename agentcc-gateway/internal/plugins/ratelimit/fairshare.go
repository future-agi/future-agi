package ratelimit

import (
	"math"
	"sync"
	"time"
)

// limitFairShare is the gateway's fair share (rate_limiting.fair_share_rpm).
var limitFairShare = limitName{"rate_limiting.fair_share_rpm",
	"this organization's fair share of this gateway's requests per minute, shared by the organizations sending requests"}

// fairShare shares a gateway's requests per minute (capacity) among the
// organizations sending requests, so one organization's burst cannot starve
// another. Each organization that sent a request in the window has an equal
// share of the capacity (rounded up, so at least 1). An organization under its
// share is admitted however much of the capacity the others have used; one at
// or past it is admitted only while some of the capacity is left, which it may
// then borrow. A burst may so use the whole capacity while no other
// organization sends, and an organization arriving after it still gets its
// share: the window's total can then pass the capacity by what the latecomers
// are owed, never by more.
//
// The no-org tenant ("") is one organization here. The window is the
// limiter's fixed one, counted in this process only.
type fairShare struct {
	mu       sync.Mutex
	capacity int64
	start    time.Time
	total    int64
	orgs     map[string]int64 // org → its requests counted in the window
}

func newFairShare(capacity int64) *fairShare {
	return &fairShare{capacity: capacity, orgs: make(map[string]int64)}
}

// admit counts a request of org in the window, or refuses it. It returns the
// window's start, for release, and the seconds until the window rolls.
func (f *fairShare) admit(org string, now time.Time) (ok bool, window time.Time, resetSeconds int) {
	f.mu.Lock()
	defer f.mu.Unlock()

	elapsed := now.Sub(f.start)
	if f.start.IsZero() || elapsed >= windowDuration {
		f.start, f.total, elapsed = now, 0, 0
		clear(f.orgs)
	}
	resetSeconds = int(math.Ceil((windowDuration - elapsed).Seconds()))
	if resetSeconds < 1 {
		resetSeconds = 1
	}

	count := f.orgs[org]
	active := int64(len(f.orgs))
	if count == 0 {
		active++ // org is sending now
	}
	share := (f.capacity + active - 1) / active
	if count >= share && f.total >= f.capacity {
		return false, f.start, resetSeconds
	}
	f.orgs[org] = count + 1
	f.total++
	return true, f.start, resetSeconds
}

// release takes back a request admit counted in the window starting at
// window, when another limit refused it. A window that has rolled since took
// the request with it.
func (f *fairShare) release(org string, window time.Time) {
	f.mu.Lock()
	defer f.mu.Unlock()

	if !f.start.Equal(window) || f.orgs[org] == 0 {
		return
	}
	f.total--
	if f.orgs[org]--; f.orgs[org] == 0 {
		delete(f.orgs, org)
	}
}
