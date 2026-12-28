package middleware

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math"
	"net/http"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ErrInFlightBodyBudgetExceeded is returned by the wrapped request body reader
// when a chunked or unknown-length request body pushes either the per-org or
// total in-flight body byte count past the configured limit.
var ErrInFlightBodyBudgetExceeded = errors.New("in-flight request body byte budget exceeded")

// bodyBudgetWait is how long a body may wait for others to finish before it is
// refused, so that a burst is served in turn. A variable for the tests.
var bodyBudgetWait = 30 * time.Second

// bodyBudgetPriorityAfter is how long a body waits before newly freed room is held
// for it so smaller bodies cannot starve it; see olderBodies. A variable for the tests.
var bodyBudgetPriorityAfter = 10 * time.Second

// maxWaitingBodies is the most bodies that wait at once.
const maxWaitingBodies = 128

// MaxInFlightBodyBytes returns middleware that bounds the total request body
// bytes currently in progress across all data-plane requests (totalLimit).
// Past it, an org still gets perOrgLimit, from a quarter more than totalLimit,
// so one org cannot shut the others out; see tryAdd. Other requests wait up to
// bodyBudgetWait, with their body unread, and are then refused with HTTP 503
// Service Unavailable and Retry-After: 1. A request that waited gets readTimeout
// again for its body, because the server's own started when the request came. A
// chunked body waits only with its first counted piece and gets no new
// readTimeout: that piece can be its last. A body that was read before does not
// wait; see WithBodyAlreadyRead. At most a quarter of maxInFlight waits.
//
// orgMax is the most one org holds at any time, 0 for no maximum, and the only
// limit without a totalLimit. Calls without a gateway key, so without
// authentication or with a license token, have none. One body larger than orgMax
// runs when its org has no other in progress.
//
// Requests that name no tenant count as one org. A body of at most 1/2048 of the
// limit is not counted: the MaxInFlight gate bounds how many of those there are,
// and large bodies must not shut them out.
//
// The backend's own key carries the platform's calls for many customers, so it
// keeps half of totalLimit past it, and may hold as much at any time.
//
// When both limits are <= 0, the middleware is a no-op.
// Health probes, /-/ control-plane routes, and requests matched by any exempt
// predicate are never counted and never shed.
func MaxInFlightBodyBytes(totalLimit, perOrgLimit, orgMax int64, maxInFlight int, readTimeout time.Duration, exempt ...func(*http.Request) bool) func(http.Handler) http.Handler {
	return NewBodyBudget(totalLimit, perOrgLimit, orgMax, maxInFlight).Limit(readTimeout, exempt...)
}

// BodyBudget is the budget of MaxInFlightBodyBytes, for the gateways that also count
// what outlives its request in it; see RoomForBatch. A nil one counts nothing.
type BodyBudget struct {
	tracker *bodyBudgetTracker
	small   int64
}

// NewBodyBudget returns the budget that MaxInFlightBodyBytes describes.
func NewBodyBudget(totalLimit, perOrgLimit, orgMax int64, maxInFlight int) *BodyBudget {
	if totalLimit <= 0 && perOrgLimit <= 0 {
		return nil
	}
	tracker := &bodyBudgetTracker{
		totalLimit:   totalLimit,
		perOrgLimit:  perOrgLimit,
		orgMax:       orgMax,
		byOrg:        make(map[string]int64),
		batchesByOrg: make(map[string]int64),
		kept:         newKeptResults(),
		places:       int(max(min(max(totalLimit, perOrgLimit)>>20, maxWaitingBodies), 1)),
	}
	if maxInFlight > 0 {
		tracker.places = max(min(tracker.places, maxInFlight/4), 1)
	}
	return &BodyBudget{tracker: tracker, small: max(totalLimit, perOrgLimit) / 2048}
}

// BodyLoan is the part of a BodyBudget that others may use while no body needs it. Its
// numbers are bytes of memory, plannedPerByte for each byte of a body. A body that waits
// gets it back. One that never waits gets in at once as if nothing were lent, and then the
// loan is wanted back too.
type BodyLoan struct {
	tracker   *bodyBudgetTracker
	most, all int64 // that this loan gives, and all loans of the budget together
	lent      int64 // by this loan; tracker.mu is held
}

// Loan returns a loan of at most so many eighths of the memory for bodies: that of the
// budget, or memory when this is less. All loans of the budget get at most seven together.
// It is nil for a budget without a total.
func (b *BodyBudget) Loan(memory, eighths int64) *BodyLoan {
	if b == nil || b.tracker.totalLimit <= 0 {
		return nil
	}
	bytes := min(memory/plannedPerByte, b.tracker.totalLimit)
	return &BodyLoan{tracker: b.tracker, most: bytes * eighths / 8, all: bytes * 7 / 8}
}

// Lend takes n bytes, unless a body waits or needs them.
func (l *BodyLoan) Lend(n int64) bool {
	b, n := l.tracker, bodyBytes(n)
	b.mu.Lock()
	defer b.mu.Unlock()
	if len(b.waiting) > 0 || l.lent+n > l.most || b.lent+n > l.all || b.planned()+n > b.totalLimit {
		b.refusedLoan = true
		return false
	}
	l.lent += n
	b.lent += n
	b.total += n
	return true
}

// GiveBack returns n bytes that Lend took.
func (l *BodyLoan) GiveBack(n int64) {
	b, n := l.tracker, bodyBytes(n)
	b.mu.Lock()
	defer b.mu.Unlock()
	l.lent -= n
	b.lent -= n
	b.total -= n
	b.wakeWaiters(time.Now())
	if b.refusedLoan {
		go b.tellBorrowers() // another one can have it; the caller holds a lock of its own
	}
}

// Wanted reports whether a body waits, or the budget is over its limit.
func (l *BodyLoan) Wanted() bool {
	l.tracker.mu.Lock()
	defer l.tracker.mu.Unlock()
	return l.tracker.wantsLoan()
}

// Notify makes the budget call changed when it wants the loan back, and when it may lend
// what it has refused.
func (l *BodyLoan) Notify(changed func()) {
	l.tracker.mu.Lock()
	defer l.tracker.mu.Unlock()
	l.tracker.borrowers = append(l.tracker.borrowers, changed)
}

func (b *bodyBudgetTracker) wantsLoan() bool {
	return b.lent > 0 && (len(b.waiting) > 0 || b.held() > b.totalLimit)
}

// held is all that is taken of the budget, the part that the results of batches borrow
// included. b.mu is held.
func (b *bodyBudgetTracker) held() int64 { return b.total + b.partOfResults(b.kept.borrowed()) }

// planned is held with the results that the running items of batches will have. b.mu is held.
func (b *bodyBudgetTracker) planned() int64 {
	return b.total + b.partOfResults(b.kept.borrowedBy(b.kept.all+b.kept.running))
}

// tellBorrowers calls those that Notify named, if something changed for them. b.mu must
// not be held: they ask for a loan, or give one back.
func (b *bodyBudgetTracker) tellBorrowers() {
	b.mu.Lock()
	var tell []func()
	if b.wantsLoan() || b.refusedLoan && len(b.waiting) == 0 && b.planned() < b.totalLimit {
		b.refusedLoan = false
		tell = b.borrowers
	}
	b.mu.Unlock()
	for _, changed := range tell {
		changed()
	}
}

// bodyBytes is the size of a body that needs n bytes of memory.
func bodyBytes(n int64) int64 { return (n + plannedPerByte - 1) / plannedPerByte }

// Limit is the middleware of MaxInFlightBodyBytes on this budget.
func (b *BodyBudget) Limit(readTimeout time.Duration, exempt ...func(*http.Request) bool) func(http.Handler) http.Handler {
	if b == nil {
		return func(next http.Handler) http.Handler { return next }
	}
	tracker, small := b.tracker, b.small
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if inFlightUncounted(r, exempt) {
				next.ServeHTTP(w, r)
				return
			}
			if r.Method == http.MethodPost && r.URL.Path == batchRoute && b.RefusedBatch(w, r) {
				return
			}
			org := bodyTenantOf(r)
			room := &bodyRoom{tracker: tracker, org: org, small: small, ofBatch: r.Context().Value(roomOfBatchKey{}) != nil}
			defer func() { tracker.release(org, room.charged.Load()) }()
			if r.ContentLength > small && !room.ofBatch {
				charge := tracker.charge(r.ContentLength, 0)
				waited, ok := tracker.add(r.Context(), org, charge, 0)
				if !ok {
					writeInFlightBodyExceeded(w, r)
					return
				}
				room.charged.Store(charge)
				if waited && readTimeout > 0 {
					// A batch item has no connection, so no deadline to set.
					_ = http.NewResponseController(w).SetReadDeadline(time.Now().Add(readTimeout))
				}
			} else if r.ContentLength < 0 && r.Body != nil {
				r.Body = &inFlightBodyReader{bodyRoom: room, rc: r.Body, ctx: r.Context()}
			}
			next.ServeHTTP(w, r.WithContext(context.WithValue(r.Context(), bodyRoomKey{}, room)))
		})
	}
}

// bodyRoom is what one request holds of the budget, until it ends.
type bodyRoom struct {
	tracker *bodyBudgetTracker
	org     bodyTenant
	small   int64 // a body up to this size is not counted
	ofBatch bool  // an item of a batch that holds its room, see BatchRoom
	charged atomic.Int64
}

type bodyRoomKey struct{}

// RoomForEntries gets the room that the list entries of body need, which r carried
// and which is in memory: a list of many short entries is a multiple of its text once
// it is decoded. lists is the route of the API whose lists they are. The entries use
// the plannedPerByte that the bytes of the body count for first, so texts of normal
// length need no more. The room is part of what r holds, and waits as a body does.
// When it reports false, the request has its answer.
func RoomForEntries(w http.ResponseWriter, r *http.Request, lists string, checks func() CallerChecks, body []byte) bool {
	room, _ := r.Context().Value(bodyRoomKey{}).(*bodyRoom)
	if room == nil {
		return true
	}
	held := room.charged.Load()
	count := countEntries(entryLists[lists], body)
	if memory, _, _, _ := count.memory(RewritingChecks); memory/plannedPerByte-held <= room.small {
		return true
	}
	memory, most, entries, each := count.memory(checks())
	more := memory/plannedPerByte - held
	if more <= room.small {
		return true
	}
	if limit := room.tracker.mostOfOneRequest(); held+more > limit {
		slog.WarnContext(r.Context(), "request body has too many list entries", "list", most.name, "entries", entries, "keys", count.keys, "body_bytes", len(body), "expected_memory_bytes", memory, "limit_bytes", limit*plannedPerByte)
		message := "The request body has too many list entries"
		switch {
		case lists == batchRoute:
			message = tooManyEntriesOfBatch
		case count.ofKeys() > memory/2:
			message = "The request body has too many keys in its objects"
		case each > 0 && count.keysOfLarge > 0:
			// How many entries are possible depends on these keys too.
			message = fmt.Sprintf("%s: %d in %q", message, entries, most.name)
		case each > 0:
			message = fmt.Sprintf("%s: %d in %q, and at most %d are possible", message, entries, most.name, limit*plannedPerByte/each)
		}
		writeGateError(w, r, errTooManyEntries(message))
		return false
	}
	if room.ofBatch {
		return true
	}
	if _, ok := room.tracker.add(r.Context(), room.org, more, held); !ok {
		writeInFlightBodyExceeded(w, r)
		return false
	}
	room.charged.Add(more)
	return true
}

func errTooManyEntries(message string) *models.APIError {
	return &models.APIError{Status: http.StatusRequestEntityTooLarge, Type: models.ErrTypeInvalidRequest, Code: "too_many_entries", Message: message}
}

// bodyWait is the context value of a request whose body does not wait as others do.
type bodyWait int

const (
	bodyWaitsUntilDeadline bodyWait = iota + 1
	bodyNeverWaits
)

type bodyWaitKey struct{}

// BodyWaitsForRoom lets a large body of a request to next wait for room until the
// request's own deadline, outside the places of the callers that wait: a batch
// item that is refused is not sent again.
func BodyWaitsForRoom(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		next.ServeHTTP(w, r.WithContext(context.WithValue(r.Context(), bodyWaitKey{}, bodyWaitsUntilDeadline)))
	})
}

// WithBodyAlreadyRead marks a request whose whole body was read before
// MaxInFlightBodyBytes: it gets its room or the refusal at once. A wait would hold
// the body in memory uncounted, and the new read timeout after it would end the
// call, because nothing is left to read.
func WithBodyAlreadyRead(ctx context.Context) context.Context {
	return context.WithValue(ctx, bodyWaitKey{}, bodyNeverWaits)
}

func writeInFlightBodyExceeded(w http.ResponseWriter, r *http.Request) {
	if r.Context().Err() != nil {
		writeGateError(w, r, models.ErrEndedBeforeCall(r.Context()))
		return
	}
	writeGateError(w, r, &models.APIError{
		Status:     http.StatusServiceUnavailable,
		Type:       models.ErrTypeServer,
		Code:       "server_overloaded",
		Message:    "Gateway in-flight request body limit exceeded; please retry after backoff",
		RetryAfter: "1",
	})
}

// AnsweredBodyWithoutRoom answers a request whose chunked body found no room, and
// reports whether it did. A handler that reads the body itself asks it before it
// calls the body invalid: a client sends a refused body again, an invalid one not.
func AnsweredBodyWithoutRoom(w http.ResponseWriter, r *http.Request) bool {
	body, ok := r.Body.(*inFlightBodyReader)
	if !ok || !body.exceeded.Load() {
		return false
	}
	writeInFlightBodyExceeded(w, r)
	return true
}

type bodyBudgetTracker struct {
	mu          sync.Mutex
	total       int64
	lent        int64 // of total, see BodyLoan
	refusedLoan bool
	borrowers   []func()
	byOrg       map[string]int64
	totalLimit  int64
	perOrgLimit int64
	orgMax      int64
	places      int            // how many bodies may wait
	waiting     []*waitingBody // the oldest first

	// What open batches hold, which is a part of total and of byOrg too.
	batches      int64
	batchesByOrg map[string]int64
	kept         keptResults
}

// bodyTenant is whom a body counts for, as inFlightTenant names it.
type bodyTenant struct {
	key             string
	backend, hasKey bool // the platform's own key, any gateway key
}

func bodyTenantOf(r *http.Request) (org bodyTenant) {
	org.key, _, org.backend = inFlightTenant(r)
	id, _ := KeyIdentity(r.Context())
	org.hasKey = id.OrgID != "" || id.KeyID != ""
	return org
}

type waitingBody struct {
	org     bodyTenant
	n       int64
	own     int64         // what its request holds already
	patient bool          // see BodyWaitsForRoom
	loans   bool          // the loans count for it: it waits until they come back
	since   time.Time     // when it started waiting
	fits    chan struct{} // closed when release has charged it
}

// mostOfOneRequest is the most that a request can hold when no other is in progress.
func (b *bodyBudgetTracker) mostOfOneRequest() int64 {
	if b.totalLimit <= 0 {
		return math.MaxInt64
	}
	return b.totalLimit + b.totalLimit/4
}

// charge is what n more bytes of a request that already holds own count as.
// One request never counts for more than totalLimit: a body larger than the
// whole budget could otherwise never run.
func (b *bodyBudgetTracker) charge(n, own int64) int64 {
	if b.totalLimit > 0 {
		return min(n, b.totalLimit-own)
	}
	return n
}

// add charges n bytes to org for a request that already holds own, and reports
// whether it waited and whether they fit. It waits up to bodyBudgetWait for other
// bodies to finish. A waiting body holds a MaxInFlight slot and, over
// HTTP/1, up to 128 KiB in its socket, so only one for each MiB of the limit may
// wait: an eighth of the limit at most. One org gets half of these places, so that
// others can wait too.
func (b *bodyBudgetTracker) add(ctx context.Context, org bodyTenant, n, own int64) (waited, ok bool) {
	patient := ctx.Value(bodyWaitKey{}) == bodyWaitsUntilDeadline
	now := time.Now()
	waits := ctx.Value(bodyWaitKey{}) != bodyNeverWaits
	w := &waitingBody{org: org, n: n, own: own, patient: patient, loans: waits, since: now, fits: make(chan struct{})}
	defer b.tellBorrowers() // the budget can be over its limit now
	b.mu.Lock()
	older := b.olderThan(len(b.waiting), now)
	if !older.holdBack(w) && b.tryAdd(w) {
		b.mu.Unlock()
		return false, true
	}
	if !waits {
		b.mu.Unlock()
		return false, false
	}
	taken, ofOrg := 0, 0
	for _, o := range b.waiting {
		if o.patient {
			continue
		}
		taken++
		if o.org.key == org.key {
			ofOrg++
		}
	}
	if !patient && (taken >= b.places || ofOrg >= (b.places+1)/2) {
		b.mu.Unlock()
		return false, false
	}
	b.waiting = append(b.waiting, w)
	b.mu.Unlock()
	b.tellBorrowers()

	var over <-chan time.Time
	if !patient {
		timeout := time.NewTimer(bodyBudgetWait)
		defer timeout.Stop()
		over = timeout.C
	}
	loans := time.NewTimer(bodyBudgetPriorityAfter)
	defer loans.Stop()
	for waits {
		select {
		case <-w.fits:
			return true, true
		case <-loans.C:
			b.countNoLoans(w)
		case <-over:
			waits = false
		case <-ctx.Done():
			waits = false
		}
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	i := slices.Index(b.waiting, w)
	if i < 0 {
		return true, true // release charged it just now
	}
	b.waiting = slices.Delete(b.waiting, i, i+1)
	b.wakeWaiters(time.Now())
	return true, false
}

// countNoLoans lets w in when it only waits for a loan to come back: a slow client can
// keep that for longer than a body may wait. The budget is over its limit then.
func (b *bodyBudgetTracker) countNoLoans(w *waitingBody) {
	defer b.tellBorrowers()
	b.mu.Lock()
	defer b.mu.Unlock()
	w.loans = false
	b.wakeWaiters(time.Now())
}

// olderBodies are bodies that have waited at least bodyBudgetPriorityAfter. They hold
// back those that came later: the ones of their own org, and all when one of them waits
// for the total. One that waits for the limit of its own org cannot use the room that
// another org leaves, and nor can the later ones of that org, which are held back by it.
type olderBodies struct {
	orgs     map[string]bool
	forTotal bool
}

// holdBack reports whether w has to leave the room to them. A body that holds a part of
// the budget already does not: it gives that part back when it is done.
func (o *olderBodies) holdBack(w *waitingBody) bool {
	return w.own <= 0 && (o.forTotal || o.orgs[w.org.key])
}

// note adds w, the next one of the line, if it has waited long enough. b.mu is held.
func (b *bodyBudgetTracker) note(o *olderBodies, w *waitingBody, now time.Time) {
	if bodyBudgetPriorityAfter <= 0 || now.Sub(w.since) < bodyBudgetPriorityAfter {
		return
	}
	if o.orgs == nil {
		o.orgs = make(map[string]bool)
	}
	o.forTotal = o.forTotal || !(w.own <= 0 && o.orgs[w.org.key]) && b.orgHasRoom(w)
	o.orgs[w.org.key] = true
}

// olderThan returns the older bodies among the first n of the line. b.mu is held.
func (b *bodyBudgetTracker) olderThan(n int, now time.Time) (o olderBodies) {
	for _, w := range b.waiting[:n] {
		b.note(&o, w, now)
	}
	return o
}

// wakeWaiters admits waiting bodies in arrival order, except those that older ones hold
// back; b.mu is held.
func (b *bodyBudgetTracker) wakeWaiters(now time.Time) {
	var older olderBodies
	for i := 0; i < len(b.waiting); {
		w := b.waiting[i]
		if older.holdBack(w) || !b.tryAdd(w) {
			b.note(&older, w, now)
			i++
			continue
		}
		b.waiting = slices.Delete(b.waiting, i, i+1) // tryAdd reads the list
		close(w.fits)
		if w.own > 0 { // an older one of its org can have no room there any more
			older = b.olderThan(i, now)
		}
	}
}

// tryAdd is add without the wait; b.mu is held. Below totalLimit any org may use
// the budget, up to orgMax. Past it only an org that stays inside its share, or has
// no other body in progress, may use a quarter more than totalLimit. When all that
// is charged belongs to bodies that wait for more, any of them may use it: they
// would wait for each other.
func (b *bodyBudgetTracker) tryAdd(w *waitingBody) bool {
	if w.n <= 0 {
		return true
	}
	if !b.fits(w) && !b.onlyWaitingBodies(w) {
		return false
	}
	b.hold(w.org, w.n)
	return true
}

func (b *bodyBudgetTracker) hold(org bodyTenant, n int64) {
	b.total += n
	if b.perOrgLimit > 0 {
		b.byOrg[org.key] += n
	}
}

// onlyWaitingBodies says whether w is in memory and no body but those that wait
// holds a part of the budget, so that w can use the rest of it.
func (b *bodyBudgetTracker) onlyWaitingBodies(w *waitingBody) bool {
	if w.own <= 0 || w.own+w.n > b.mostOfOneRequest() {
		return false
	}
	running := b.usedBeside(w) - w.own
	for _, o := range b.waiting {
		if o != w {
			running -= o.own
		}
	}
	return running <= 0
}

// mostOfOrg is the most that org may hold at any time.
func (b *bodyBudgetTracker) mostOfOrg(org bodyTenant) int64 {
	switch {
	case b.orgMax <= 0 || !org.hasKey:
		return math.MaxInt64
	case org.backend:
		return max(b.orgMax, b.totalLimit/2)
	default:
		return b.orgMax
	}
}

// usedBeside is what counts of the budget for w: for one that cannot wait for a loan to
// come back, or has waited long enough for it, all but the loans.
func (b *bodyBudgetTracker) usedBeside(w *waitingBody) int64 {
	if w.loans {
		return b.total
	}
	return b.total - b.lent
}

// orgHasRoom says whether w stays within the most that its org may hold, or is the only
// body of its org in progress.
func (b *bodyBudgetTracker) orgHasRoom(w *waitingBody) bool {
	held := b.byOrg[w.org.key]
	return held <= w.own || w.n <= b.mostOfOrg(w.org)-held
}

func (b *bodyBudgetTracker) fits(w *waitingBody) bool {
	org, n, own, used := w.org, w.n, w.own, b.usedBeside(w)
	if !b.orgHasRoom(w) {
		return false
	}
	if b.total-b.lent-b.batches > own { // a body alone gets in whatever batches keep
		used += b.partOfResults(b.kept.borrowed())
	}
	if b.totalLimit > 0 && n > b.totalLimit-used {
		if b.perOrgLimit <= 0 || n > b.totalLimit+b.totalLimit/4-used {
			return false
		}
		share := b.perOrgLimit
		if org.backend {
			share = max(share, b.totalLimit/2)
		}
		if held := b.byOrg[org.key]; held > own && n > share-held {
			return false
		}
	}
	return true
}

// release gives n bytes of org back, and lets each waiting body in that now fits,
// the oldest first. A smaller body can pass an older one that does not fit yet; see
// olderBodies.
func (b *bodyBudgetTracker) release(org bodyTenant, n int64) {
	if n <= 0 {
		return
	}
	defer b.tellBorrowers()
	b.mu.Lock()
	defer b.mu.Unlock()
	b.total -= n
	if b.total < 0 {
		b.total = 0
	}
	if b.perOrgLimit > 0 {
		rem := b.byOrg[org.key] - n
		if rem <= 0 {
			delete(b.byOrg, org.key)
		} else {
			b.byOrg[org.key] = rem
		}
	}
	b.wakeWaiters(time.Now())
}

type inFlightBodyReader struct {
	*bodyRoom
	rc       io.ReadCloser
	ctx      context.Context
	read     int64
	exceeded atomic.Bool
}

func (r *inFlightBodyReader) Read(p []byte) (int, error) {
	if r.exceeded.Load() {
		return 0, ErrInFlightBodyBudgetExceeded
	}
	n, err := r.rc.Read(p)
	r.read += int64(n)
	if n > 0 && r.read > r.small {
		own, more := r.charged.Load(), int64(n)
		if own == 0 {
			more = r.read
		}
		ctx := r.ctx
		if own > 0 {
			ctx = WithBodyAlreadyRead(ctx) // two half-read bodies would wait for each other
		}
		charge := r.tracker.charge(more, own)
		if _, ok := r.tracker.add(ctx, r.org, charge, own); !ok {
			r.exceeded.Store(true)
			return 0, ErrInFlightBodyBudgetExceeded
		}
		r.charged.Add(charge)
	}
	return n, err
}

func (r *inFlightBodyReader) Close() error {
	return r.rc.Close()
}
