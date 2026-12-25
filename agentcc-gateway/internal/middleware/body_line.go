package middleware

import (
	"context"
	"math"
	"net/http"
	"slices"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	// maxSmallBody is the size up to which a body never waits for its turn.
	maxSmallBody = 16 << 10
	// bytesPerSecond turns the time of a turn into a cost: one that took longer than
	// its body is large costs its time.
	bytesPerSecond = 32 << 20
)

// BodyLine lets a few large request bodies be decoded at once and the others wait
// for their turn. Decoding is work for the CPU, and so the short checks that every
// call needs stay fast.
//
// The next turn goes to the tenant whose bodies cost least so far, by their size or
// by the time they took, so one with many, large or slow bodies does not keep the
// others waiting. A tenant that comes back
// after a pause starts at the least cost of those that are there: a pause saves
// no turns. When maxWaiting bodies wait, a new one takes the place of the newest
// body of the tenant that has the most there, if its own has at least two fewer.
type BodyLine struct {
	// Wait is how long a body waits for its turn before it is refused.
	Wait time.Duration
	// Hold is how long a body keeps others waiting at most: after it, a slow one
	// lets the next in. Its bytes stay counted until its request ends.
	Hold time.Duration

	places     int
	maxWaiting int

	mu      sync.Mutex
	taken   int
	last    *lineTenant // that had the last turn
	waiting []*lineBody // the oldest first
	tenants map[string]*lineTenant
}

type lineTenant struct {
	cost    int64 // of the bodies that had their turn
	bodies  int   // that wait or are being decoded
	waiting int   // that count for maxWaiting
	backend bool
}

type lineBody struct {
	tenant  *lineTenant
	cost    int64
	patient bool          // see BodyWaitsForRoom
	called  chan struct{} // closed with its turn, or when it lost its place in the line
	refused bool
}

// NewBodyLine returns a line that lets places bodies be decoded at once while at
// most maxWaiting wait. Half of the maxInFlight requests that the gateway takes
// stays free for calls that do not wait here.
func NewBodyLine(places, maxWaiting, maxInFlight int) *BodyLine {
	if maxInFlight > 0 {
		maxWaiting = max(min(maxWaiting, maxInFlight/2), 1)
	}
	return &BodyLine{Wait: 10 * time.Second, Hold: time.Second / 4, places: places, maxWaiting: maxWaiting, tenants: make(map[string]*lineTenant)}
}

// Enter waits for the turn of body, which r carried and which is in memory. The
// caller decodes it with the context it returns, and calls leave at the end; the
// pipeline calls it first, see models.LeaveBodyLine. When ok is false, the
// request has its answer.
func (l *BodyLine) Enter(w http.ResponseWriter, r *http.Request, body []byte) (ctx context.Context, leave func(), ok bool) {
	ctx = r.Context()
	if len(body) <= maxSmallBody {
		return ctx, func() {}, true
	}
	key, _, backend := inFlightTenant(r)
	cost := bodyCost(body)
	if !l.wait(ctx, key, backend, cost) {
		if ctx.Err() != nil {
			writeGateError(w, r, models.ErrEndedBeforeCall(ctx))
			return ctx, nil, false
		}
		writeGateError(w, r, &models.APIError{
			Status:     http.StatusServiceUnavailable,
			Type:       models.ErrTypeServer,
			Code:       "server_overloaded",
			Message:    "Gateway has too many large requests waiting; please retry after backoff",
			RetryAfter: "1",
		})
		return ctx, nil, false
	}
	start := time.Now()
	giveBack := sync.OnceFunc(func() {
		l.giveBack(key, int64(time.Since(start).Seconds()*bytesPerSecond)-cost)
	})
	hold := time.AfterFunc(l.Hold, giveBack)
	leave = func() {
		hold.Stop()
		giveBack()
	}
	return models.WithBodyLine(ctx, leave), leave, true
}

// bodyCost is the work that decoding body is expected to be, in bytes.
func bodyCost(body []byte) int64 { return int64(len(body)) }

// wait reports whether a body of the tenant got its turn. A patient body waits
// until its own deadline and takes no place in the line from the others.
func (l *BodyLine) wait(ctx context.Context, key string, backend bool, cost int64) bool {
	patient := ctx.Value(bodyWaitKey{}) == bodyWaitsUntilDeadline
	l.mu.Lock()
	t := l.tenant(key, backend)
	b := &lineBody{tenant: t, cost: cost, patient: patient, called: make(chan struct{})}
	if l.taken < l.places {
		t.bodies++
		l.call(b)
		l.mu.Unlock()
		return true
	}
	if !patient {
		if l.lineLength() >= l.maxWaiting && !l.makeRoom(t.waiting) {
			l.forgetIdle()
			l.mu.Unlock()
			return false
		}
		t.waiting++
	}
	t.bodies++
	l.waiting = append(l.waiting, b)
	l.mu.Unlock()

	var over <-chan time.Time
	if !patient {
		timeout := time.NewTimer(l.Wait)
		defer timeout.Stop()
		over = timeout.C
	}
	select {
	case <-b.called:
		return !b.refused
	case <-over:
	case <-ctx.Done():
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	i := slices.Index(l.waiting, b)
	if i < 0 {
		return !b.refused // called just now
	}
	l.remove(i)
	t.bodies--
	l.forgetIdle()
	return false
}

// tenant is the record of key; l.mu is held here and below.
func (l *BodyLine) tenant(key string, backend bool) *lineTenant {
	t := l.tenants[key]
	if t == nil {
		t = &lineTenant{backend: backend}
		l.tenants[key] = t
	}
	if t.bodies == 0 {
		if least, busy := l.leastCost(); busy {
			t.cost = max(t.cost, least)
		}
	}
	return t
}

// leastCost is the least cost of a tenant that has bodies here.
func (l *BodyLine) leastCost() (least int64, busy bool) {
	least = math.MaxInt64
	for _, t := range l.tenants {
		if t.bodies > 0 {
			least, busy = min(least, t.cost), true
		}
	}
	return least, busy
}

// forgetIdle drops each tenant without bodies here, unless it is still ahead of
// the others: its next body has to wait for them.
func (l *BodyLine) forgetIdle() {
	least, busy := l.leastCost()
	for key, t := range l.tenants {
		if t.bodies == 0 && (!busy || t.cost <= least) {
			delete(l.tenants, key)
		}
	}
}

func (l *BodyLine) lineLength() int {
	n := 0
	for _, t := range l.tenants {
		n += t.waiting
	}
	return n
}

// makeRoom refuses the newest waiting body of the tenant that has the most, when
// that is at least two more than own. The backend's own key carries the calls of
// many customers, so it keeps half of the line.
func (l *BodyLine) makeRoom(own int) bool {
	last := -1
	for i := len(l.waiting) - 1; i >= 0; i-- {
		b := l.waiting[i]
		if b.patient || b.tenant.backend && b.tenant.waiting <= l.maxWaiting/2 {
			continue
		}
		if last < 0 || b.tenant.waiting > l.waiting[last].tenant.waiting {
			last = i
		}
	}
	if last < 0 || l.waiting[last].tenant.waiting < own+2 {
		return false
	}
	b := l.remove(last)
	b.tenant.bodies--
	b.refused = true
	close(b.called)
	return true
}

func (l *BodyLine) remove(i int) *lineBody {
	b := l.waiting[i]
	l.waiting = slices.Delete(l.waiting, i, i+1)
	if !b.patient {
		b.tenant.waiting--
	}
	return b
}

func (l *BodyLine) call(b *lineBody) {
	l.taken++
	l.last = b.tenant
	b.tenant.cost += b.cost / l.share(b.tenant)
	close(b.called)
}

// share is how many times the turns of another tenant t gets. The backend's own key
// carries the calls of many customers, so it gets as many as all others together.
func (l *BodyLine) share(t *lineTenant) int64 {
	if !t.backend {
		return 1
	}
	others := int64(0)
	for _, o := range l.tenants {
		if o != t && o.bodies > 0 {
			others++
		}
	}
	return max(others, 1)
}

// giveBack ends the turn of a body of the tenant. more is what it cost past what was
// expected.
func (l *BodyLine) giveBack(key string, more int64) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.taken--
	t := l.tenants[key]
	t.bodies--
	t.cost += max(more, 0) / l.share(t)
	for l.taken < l.places && len(l.waiting) > 0 {
		l.call(l.remove(l.next()))
	}
	l.forgetIdle()
}

// next is the oldest body of the tenant with the least cost, and not of the one
// that had the last turn when another has the same. A body that waits until its own
// deadline goes after the others of its tenant.
func (l *BodyLine) next() int {
	best := 0
	for i, b := range l.waiting {
		first := l.waiting[best]
		if b.tenant == first.tenant && first.patient && !b.patient ||
			b.tenant.cost < first.tenant.cost ||
			b.tenant.cost == first.tenant.cost && first.tenant == l.last && b.tenant != l.last {
			best = i
		}
	}
	return best
}
