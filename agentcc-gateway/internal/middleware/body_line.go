package middleware

import (
	"cmp"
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
	// earlyPrice is what a turn before its age costs a tenant: for each byte of it,
	// that many bytes of its oldest work come next. So the oldest gets three quarters.
	earlyPrice = 3
	// guestShare is how many times larger all bodies at work are than one that gets its
	// turn beside them, and maxGuests how many there can be.
	guestShare = 10
	maxGuests  = 2
)

// BodyLine lets a few large request bodies and answers be worked on at once and the
// others wait for their turn. Decoding is work for the CPU, and so the short checks
// that every call needs stay fast.
//
// The next turn goes to the tenant whose bodies and answers cost least so far, by
// their size or by the time they took, so one with many, large or slow ones does not
// keep the others waiting. A tenant that comes back after a pause starts at the least
// cost of those that are there: a pause saves no turns.
//
// Of one tenant the oldest goes first, but a part of its turns goes to a body that has
// waited for five seconds, and then to the cheapest: so a small one does not wait
// for all the large ones before it.
//
// A much smaller body does not wait for the end of a large one: it gets its turn beside
// one that has had Alone for itself.
//
// When maxWaiting bodies wait, a new one takes the place of a body that has waited for
// Wait, or else that of the newest body of the tenant that has the most there, if its
// own has at least two fewer.
type BodyLine struct {
	// Wait is how long a body waits before it gives its place in a full line to a new
	// one. It is refused after Wait or at the end of WaitForHalfOfTheTime, the later one.
	Wait time.Duration
	// Late is how long a body waits before it goes ahead of the cheaper work of its
	// tenant.
	Late time.Duration
	// Hold is how long a body keeps others waiting at most: after it, a slow one
	// lets the next in. Its bytes stay counted until its request ends.
	Hold time.Duration
	// Alone is how long a body has its turn before one of a tenth of its size gets one
	// beside it.
	Alone time.Duration
	// AnswerHold is Hold for one step of the work on an answer.
	AnswerHold time.Duration

	places     int // for bodies and answers together
	bodyPlaces int
	maxWaiting int

	mu      sync.Mutex
	taken   int         // places
	bodies  []*lineWork // that have their turn, the first one first
	guests  int         // of bodies, in no place
	arrived int64       // how many bodies and answers have come
	last    *lineTenant // that had the last turn
	waiting []*lineWork // the oldest first
	tenants map[string]*lineTenant
}

type lineTenant struct {
	cost    int64 // of what had its turn
	here    int   // bodies and answers that wait or have their turn
	waiting int   // bodies that count for maxWaiting
	early   int64 // what its turns before their age still owe to its oldest; below 0, what they may take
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
	came    time.Time
	began   time.Time     // when its turn came
	guest   bool          // it has its turn beside larger bodies, in no place
	early   bool          // it had its turn before its age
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
		Wait: 30 * time.Second, Late: 5 * time.Second, Hold: 5 * time.Second, Alone: time.Second / 4, AnswerHold: time.Second,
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
	b := l.wait(ctx, key, backend, cost)
	if b == nil {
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
	leave = l.turn(b, l.Hold)
	return models.WithBodyLine(ctx, leave), leave, true
}

// AnswerTurns lets each step of the work on the answer that the request of ctx got
// wait for its turn: one takes a turn for a text of size bytes, and leave ends it. A
// step must not wait for anything while it has its turn.
//
// An answer is paid for. So it waits without a limit, also after its caller left, and
// is never refused. A later step is as old as the first, so it goes before the first step
// of a later answer that is as large.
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
		return l.turn(a, l.AnswerHold)
	}
}

// turn starts the turn of w, which lets the next in after hold at the latest. leave
// ends it.
func (l *BodyLine) turn(w *lineWork, hold time.Duration) (leave func()) {
	start := time.Now()
	giveBack := sync.OnceFunc(func() {
		l.giveBack(w, int64(time.Since(start).Seconds()*bytesPerSecond)-w.cost)
	})
	late := time.AfterFunc(hold, giveBack)
	beside := late
	if w.kind != anAnswer {
		beside = time.AfterFunc(l.Alone, l.callNext)
	}
	return func() {
		beside.Stop()
		late.Stop()
		giveBack()
	}
}

// bodyCost is the work that decoding body is expected to be, in bytes.
func bodyCost(body []byte) int64 { return int64(len(body)) }

// wait returns a body of the tenant that got its turn, or nil. A patient body waits
// until its own deadline and takes no place in the line from the others.
func (l *BodyLine) wait(ctx context.Context, key string, backend bool, cost int64) *lineWork {
	kind := aBody
	if ctx.Value(bodyWaitKey{}) == bodyWaitsUntilDeadline {
		kind = aPatientBody
	}
	l.mu.Lock()
	t := l.tenant(key, backend)
	b := &lineWork{tenant: t, kind: kind, cost: cost}
	if kind == aBody && !l.fits(b) && l.lineLength() >= l.maxWaiting && !l.makeRoom(t.waiting) {
		l.forgetIdle()
		l.mu.Unlock()
		return nil
	}
	b.age = l.nextAge()
	l.enter(b)
	l.mu.Unlock()

	var over <-chan time.Time
	if kind == aBody {
		timeout := time.NewTimer(longestWait(ctx, l.Wait))
		defer timeout.Stop()
		over = timeout.C
	}
	select {
	case <-b.called:
		return b.served()
	case <-over:
	case <-ctx.Done():
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	i := slices.Index(l.waiting, b)
	if i < 0 {
		return b.served() // called just now
	}
	l.remove(i)
	t.here--
	l.forgetIdle()
	return nil
}

// served is b with its turn, or nil when it lost its place in the line.
func (b *lineWork) served() *lineWork {
	if b.refused {
		return nil
	}
	return b
}

// nextAge is the age of what comes now; l.mu is held here and below.
func (l *BodyLine) nextAge() int64 {
	l.arrived++
	return l.arrived
}

// free reports whether there is a place for work of kind.
func (l *BodyLine) free(kind lineKind) bool {
	return l.taken < l.places && (kind == anAnswer || len(l.bodies)-l.guests < l.bodyPlaces)
}

// fits reports whether w can have its turn at once: in a place, or beside the bodies at
// work when the smallest of them is much larger and has had Alone for itself.
func (l *BodyLine) fits(w *lineWork) bool {
	if l.free(w.kind) {
		return true
	}
	if w.kind == anAnswer || l.guests == maxGuests || len(l.bodies) == 0 {
		return false
	}
	least := slices.MinFunc(l.bodies, func(a, b *lineWork) int { return cmp.Compare(a.cost, b.cost) })
	return w.cost <= least.cost/guestShare && time.Since(least.began) >= l.Alone
}

// enter gives w its turn, or its place in the line behind all that is older. While a
// place is free for a kind, none of it waits.
func (l *BodyLine) enter(w *lineWork) *lineWork {
	w.called, w.came = make(chan struct{}), time.Now()
	w.tenant.here++
	if l.fits(w) {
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

// makeRoom refuses the newest waiting body that has waited for Wait, so that the longer
// wait takes no place from others. Without one, it refuses the newest body of the tenant
// that has the most, when that is at least two more than own. The backend's own key
// carries the calls of many customers, so it keeps half of the line there.
func (l *BodyLine) makeRoom(own int) bool {
	last, late := -1, false
	for i := len(l.waiting) - 1; i >= 0 && !late; i-- {
		b := l.waiting[i]
		if b.kind != aBody {
			continue
		}
		if late = time.Since(b.came) >= l.Wait; late {
			last = i
			continue
		}
		if b.tenant.backend && b.tenant.waiting <= l.maxWaiting/2 {
			continue
		}
		if last < 0 || b.tenant.waiting > l.waiting[last].tenant.waiting {
			last = i
		}
	}
	if last < 0 || !late && l.waiting[last].tenant.waiting < own+2 {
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
	b.began, b.guest = time.Now(), !l.free(b.kind)
	if b.guest {
		l.guests++
	} else {
		l.taken++
	}
	if b.kind != anAnswer {
		l.bodies = append(l.bodies, b)
	}
	l.last = b.tenant
	b.tenant.cost += b.cost / l.share(b.tenant)
	b.tenant.settle(b.early, b.cost, b.cost)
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

// settle counts cost of a turn of t, early or by age, whose whole cost is all so far.
// One by age gives the early ones no more than its own size, however little they took.
func (t *lineTenant) settle(early bool, cost, all int64) {
	if early {
		t.early += earlyPrice * cost
	} else {
		t.early = min(t.early, max(t.early-cost, -all))
	}
}

// giveBack ends the turn of w. more is what it cost past what was expected.
func (l *BodyLine) giveBack(w *lineWork, more int64) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if w.guest {
		l.guests--
	} else {
		l.taken--
	}
	if i := slices.Index(l.bodies, w); i >= 0 {
		l.bodies = slices.Delete(l.bodies, i, i+1)
	}
	t := w.tenant
	t.here--
	more = max(more, 0)
	t.cost += more / l.share(t)
	t.settle(w.early, more, w.cost+more)
	l.callAll()
	l.forgetIdle()
}

// callNext gives those their turn that can have it by now.
func (l *BodyLine) callNext() {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.callAll()
}

func (l *BodyLine) callAll() {
	for i := l.next(); i >= 0; i = l.next() {
		l.call(l.remove(i))
	}
}

// next is what has the next turn, -1 for none: of all that can have it, the
// next one of the tenant with the least cost, and not of the one that had the last turn
// when another has the same.
func (l *BodyLine) next() int {
	var t *lineTenant
	for _, b := range l.waiting {
		if l.fits(b) && (t == nil || b.tenant.cost < t.cost ||
			b.tenant.cost == t.cost && t == l.last && b.tenant != l.last) {
			t = b.tenant
		}
	}
	if t == nil {
		return -1
	}
	return l.nextOf(t)
}

// nextOf is what of t has the next turn: the oldest, or before its age a body that has
// waited for five seconds, or else the cheapest. A body that waits until its own
// deadline goes after the others.
func (l *BodyLine) nextOf(t *lineTenant) int {
	oldest, early := -1, -1
	for i, b := range l.waiting {
		if b.tenant != t || !l.fits(b) {
			continue
		}
		if oldest < 0 || l.waiting[oldest].kind == aPatientBody && b.kind != aPatientBody {
			oldest, early = i, i
			continue
		}
		if b.kind == aPatientBody && l.waiting[oldest].kind != aPatientBody {
			continue
		}
		first := l.waiting[early]
		if late, before := l.late(b), l.late(first); late && !before || late == before && !late && b.cost < first.cost {
			early = i
		}
	}
	if early == oldest || t.early > 0 {
		return oldest
	}
	l.waiting[early].early = true
	return early
}

// late reports whether b is a body that has waited for l.Late.
func (l *BodyLine) late(b *lineWork) bool {
	return b.kind == aBody && time.Since(b.came) > l.Late
}
