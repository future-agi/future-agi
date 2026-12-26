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

// BodyLine lets a few large request bodies and answers be worked on at once and the
// others wait for their turn. Decoding is work for the CPU, and so the short checks
// that every call needs stay fast.
//
// The next turn goes to the tenant whose bodies and answers cost least so far, by
// their size or by the time they took, so one with many, large or slow ones does not
// keep the others waiting. A tenant that comes back after a pause starts at the least
// cost of those that are there: a pause saves no turns. When maxWaiting bodies wait,
// a new one takes the place of the newest body of the tenant that has the most there,
// if its own has at least two fewer.
type BodyLine struct {
	// Wait is how long a body waits for its turn before it is refused.
	Wait time.Duration
	// Hold is how long a body keeps others waiting at most: after it, a slow one
	// lets the next in. Its bytes stay counted until its request ends.
	Hold time.Duration
	// AnswerHold is Hold for one step of the work on an answer.
	AnswerHold time.Duration

	places     int // for bodies and answers together
	bodyPlaces int
	maxWaiting int

	mu      sync.Mutex
	taken   int
	bodies  int         // of taken
	arrived int64       // how many bodies and answers have come
	last    *lineTenant // that had the last turn
	waiting []*lineWork // the oldest first
	tenants map[string]*lineTenant
}

type lineTenant struct {
	cost    int64 // of what had its turn
	here    int   // bodies and answers that wait or have their turn
	waiting int   // bodies that count for maxWaiting
	backend bool
}

// lineKind is what waits in the line.
type lineKind int

const (
	aBody        lineKind = iota
	aPatientBody          // see BodyWaitsForRoom
	anAnswer              // see AnswerTurns
)

// lineWork is a body, or one step of the work on an answer.
type lineWork struct {
	tenant  *lineTenant
	kind    lineKind
	age     int64 // arrived, when its body or answer came
	cost    int64
	called  chan struct{} // closed with its turn, or when it lost its place in the line
	refused bool
}

// NewBodyLine returns a line that lets places bodies and answers be worked on at
// once, bodyPlaces of them bodies, while at most maxWaiting bodies wait. Half of the
// maxInFlight requests that the gateway takes stays free for calls that do not wait
// here.
func NewBodyLine(places, bodyPlaces, maxWaiting, maxInFlight int) *BodyLine {
	if maxInFlight > 0 {
		maxWaiting = max(min(maxWaiting, maxInFlight/2), 1)
	}
	return &BodyLine{
		Wait: 10 * time.Second, Hold: time.Second / 4, AnswerHold: time.Second,
		places: places, bodyPlaces: bodyPlaces, maxWaiting: maxWaiting,
		tenants: make(map[string]*lineTenant),
	}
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
	leave = l.turn(key, aBody, cost, l.Hold)
	return models.WithBodyLine(ctx, leave), leave, true
}

// AnswerTurns lets each step of the work on the answer that the request of ctx got
// wait for its turn: one takes a turn for a text of size bytes, and leave ends it. A
// step must not wait for anything while it has its turn.
//
// An answer is paid for. So it waits without a limit, also after its caller left, and
// is never refused. Of one tenant the oldest goes first, bodies and answers alike, and
// a later step is as old as the first: what the gateway has begun, it ends first.
func (l *BodyLine) AnswerTurns(ctx context.Context) func(size int) (leave func()) {
	key, _, backend := inFlightTenantOf(ctx)
	var age int64
	return func(size int) func() {
		cost := int64(size)
		l.mu.Lock()
		if age == 0 {
			age = l.nextAge()
		}
		a := l.enter(&lineWork{tenant: l.tenant(key, backend), kind: anAnswer, age: age, cost: cost})
		l.mu.Unlock()
		<-a.called
		return l.turn(key, anAnswer, cost, l.AnswerHold)
	}
}

// turn starts the turn of work with cost, which lets the next in after hold at the
// latest. leave ends it.
func (l *BodyLine) turn(key string, kind lineKind, cost int64, hold time.Duration) (leave func()) {
	start := time.Now()
	giveBack := sync.OnceFunc(func() {
		l.giveBack(key, kind, int64(time.Since(start).Seconds()*bytesPerSecond)-cost)
	})
	late := time.AfterFunc(hold, giveBack)
	return func() {
		late.Stop()
		giveBack()
	}
}

// bodyCost is the work that decoding body is expected to be, in bytes.
func bodyCost(body []byte) int64 { return int64(len(body)) }

// wait reports whether a body of the tenant got its turn. A patient body waits
// until its own deadline and takes no place in the line from the others.
func (l *BodyLine) wait(ctx context.Context, key string, backend bool, cost int64) bool {
	kind := aBody
	if ctx.Value(bodyWaitKey{}) == bodyWaitsUntilDeadline {
		kind = aPatientBody
	}
	l.mu.Lock()
	t := l.tenant(key, backend)
	if kind == aBody && !l.free(kind) && l.lineLength() >= l.maxWaiting && !l.makeRoom(t.waiting) {
		l.forgetIdle()
		l.mu.Unlock()
		return false
	}
	b := l.enter(&lineWork{tenant: t, kind: kind, age: l.nextAge(), cost: cost})
	l.mu.Unlock()

	var over <-chan time.Time
	if kind == aBody {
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
	t.here--
	l.forgetIdle()
	return false
}

// nextAge is the age of what comes now; l.mu is held here and below.
func (l *BodyLine) nextAge() int64 {
	l.arrived++
	return l.arrived
}

// free reports whether work of kind can have its turn at once.
func (l *BodyLine) free(kind lineKind) bool {
	return l.taken < l.places && (kind == anAnswer || l.bodies < l.bodyPlaces)
}

// enter gives w its turn, or its place in the line behind all that is older. While a
// place is free for a kind, none of it waits.
func (l *BodyLine) enter(w *lineWork) *lineWork {
	w.called = make(chan struct{})
	w.tenant.here++
	if l.free(w.kind) {
		l.call(w)
		return w
	}
	if w.kind == aBody {
		w.tenant.waiting++
	}
	i := len(l.waiting)
	for i > 0 && l.waiting[i-1].age > w.age {
		i--
	}
	l.waiting = slices.Insert(l.waiting, i, w)
	return w
}

// tenant is the record of key.
func (l *BodyLine) tenant(key string, backend bool) *lineTenant {
	t := l.tenants[key]
	if t == nil {
		t = &lineTenant{backend: backend}
		l.tenants[key] = t
	}
	if t.here == 0 {
		if least, busy := l.leastCost(); busy {
			t.cost = max(t.cost, least)
		}
	}
	return t
}

// leastCost is the least cost of a tenant that has something here.
func (l *BodyLine) leastCost() (least int64, busy bool) {
	least = math.MaxInt64
	for _, t := range l.tenants {
		if t.here > 0 {
			least, busy = min(least, t.cost), true
		}
	}
	return least, busy
}

// forgetIdle drops each tenant that has nothing here, unless it is still ahead of
// the others: what comes next from it has to wait for them.
func (l *BodyLine) forgetIdle() {
	least, busy := l.leastCost()
	for key, t := range l.tenants {
		if t.here == 0 && (!busy || t.cost <= least) {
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
		if b.kind != aBody || b.tenant.backend && b.tenant.waiting <= l.maxWaiting/2 {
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
	b.tenant.here--
	b.refused = true
	close(b.called)
	return true
}

func (l *BodyLine) remove(i int) *lineWork {
	b := l.waiting[i]
	l.waiting = slices.Delete(l.waiting, i, i+1)
	if b.kind == aBody {
		b.tenant.waiting--
	}
	return b
}

func (l *BodyLine) call(b *lineWork) {
	l.taken++
	if b.kind != anAnswer {
		l.bodies++
	}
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
		if o != t && o.here > 0 {
			others++
		}
	}
	return max(others, 1)
}

// giveBack ends the turn of work of the tenant. more is what it cost past what was
// expected.
func (l *BodyLine) giveBack(key string, kind lineKind, more int64) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.taken--
	if kind != anAnswer {
		l.bodies--
	}
	t := l.tenants[key]
	t.here--
	t.cost += max(more, 0) / l.share(t)
	for i := l.next(); i >= 0; i = l.next() {
		l.call(l.remove(i))
	}
	l.forgetIdle()
}

// next is what has the next turn, -1 for none: of all that a place is free for, the
// oldest of the tenant with the least cost, and not of the one that had the last turn
// when another has the same. A body that waits until its own deadline goes after the
// others of its tenant.
func (l *BodyLine) next() int {
	best := -1
	for i, b := range l.waiting {
		if !l.free(b.kind) {
			continue
		}
		if best < 0 {
			best = i
			continue
		}
		first := l.waiting[best]
		if b.tenant == first.tenant && first.kind == aPatientBody && b.kind != aPatientBody ||
			b.tenant.cost < first.tenant.cost ||
			b.tenant.cost == first.tenant.cost && first.tenant == l.last && b.tenant != l.last {
			best = i
		}
	}
	return best
}
