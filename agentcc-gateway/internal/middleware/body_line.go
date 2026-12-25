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

// maxSmallBody is the size up to which a body never waits for its turn.
const maxSmallBody = 16 << 10

// BodyLine lets a few large request bodies be decoded at once and the others wait
// for their turn. Decoding is work for the CPU: many bodies at once are all slow,
// and the short checks of every other call wait behind them.
//
// The next turn goes to the tenant whose bodies cost least so far, so one with
// many or large bodies does not keep the others waiting. A tenant that comes back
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
// most maxWaiting wait, but no more than a quarter of maxInFlight.
func NewBodyLine(places, maxWaiting, maxInFlight int) *BodyLine {
	if maxInFlight > 0 {
		maxWaiting = max(min(maxWaiting, maxInFlight/4), 1)
	}
	return &BodyLine{Wait: 10 * time.Second, Hold: time.Second, places: places, maxWaiting: maxWaiting, tenants: make(map[string]*lineTenant)}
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
	if !l.wait(ctx, key, backend, bodyCost(body)) {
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
	giveBack := sync.OnceFunc(func() { l.giveBack(key) })
	hold := time.AfterFunc(l.Hold, giveBack)
	leave = func() {
		hold.Stop()
		giveBack()
	}
	return models.WithBodyLine(ctx, leave), leave, true
}

// bodyCost is the work that decoding body is expected to be.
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
	b.tenant.cost += b.cost
	close(b.called)
}

func (l *BodyLine) giveBack(key string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.taken--
	l.tenants[key].bodies--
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
