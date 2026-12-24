package middleware

import (
	"context"
	"errors"
	"io"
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
	if totalLimit <= 0 && perOrgLimit <= 0 {
		return func(next http.Handler) http.Handler { return next }
	}
	tracker := &bodyBudgetTracker{
		totalLimit:  totalLimit,
		perOrgLimit: perOrgLimit,
		orgMax:      orgMax,
		byOrg:       make(map[string]int64),
		places:      int(max(min(max(totalLimit, perOrgLimit)>>20, maxWaitingBodies), 1)),
	}
	if maxInFlight > 0 {
		tracker.places = max(min(tracker.places, maxInFlight/4), 1)
	}
	small := max(totalLimit, perOrgLimit) / 2048
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if inFlightUncounted(r, exempt) {
				next.ServeHTTP(w, r)
				return
			}
			var org bodyTenant
			org.key, _, org.backend = inFlightTenant(r)
			id, _ := KeyIdentity(r.Context())
			org.hasKey = id.OrgID != "" || id.KeyID != ""
			if r.ContentLength > small {
				charge := tracker.charge(r.ContentLength, 0)
				waited, ok := tracker.add(r.Context(), org, charge, 0)
				if !ok {
					writeInFlightBodyExceeded(w, r)
					return
				}
				defer tracker.release(org, charge)
				if waited && readTimeout > 0 {
					// A batch item has no connection, so no deadline to set.
					_ = http.NewResponseController(w).SetReadDeadline(time.Now().Add(readTimeout))
				}
				next.ServeHTTP(w, r)
				return
			}
			if r.ContentLength < 0 && r.Body != nil {
				reader := &inFlightBodyReader{
					rc:      r.Body,
					ctx:     r.Context(),
					tracker: tracker,
					org:     org,
					small:   small,
				}
				r.Body = reader
				defer func() {
					tracker.release(org, reader.charged.Load())
				}()
			}
			next.ServeHTTP(w, r)
		})
	}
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
	byOrg       map[string]int64
	totalLimit  int64
	perOrgLimit int64
	orgMax      int64
	places      int            // how many bodies may wait
	waiting     []*waitingBody // the oldest first
}

// bodyTenant is whom a body counts for, as inFlightTenant names it.
type bodyTenant struct {
	key             string
	backend, hasKey bool // the platform's own key, any gateway key
}

type waitingBody struct {
	org     bodyTenant
	n       int64
	patient bool          // see BodyWaitsForRoom
	fits    chan struct{} // closed when release has charged it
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
// bodies to finish, unless part of it is in memory already: two half-read bodies
// would wait for each other. A waiting body holds a MaxInFlight slot and, over
// HTTP/1, up to 128 KiB in its socket, so only one for each MiB of the limit may
// wait: an eighth of the limit at most. One org gets half of these places, so that
// others can wait too.
func (b *bodyBudgetTracker) add(ctx context.Context, org bodyTenant, n, own int64) (waited, ok bool) {
	b.mu.Lock()
	if b.tryAdd(org, n, own) {
		b.mu.Unlock()
		return false, true
	}
	if own > 0 || ctx.Value(bodyWaitKey{}) == bodyNeverWaits {
		b.mu.Unlock()
		return false, false
	}
	patient := ctx.Value(bodyWaitKey{}) == bodyWaitsUntilDeadline
	taken, ofOrg := 0, 0
	for _, w := range b.waiting {
		if w.patient {
			continue
		}
		taken++
		if w.org.key == org.key {
			ofOrg++
		}
	}
	if !patient && (taken >= b.places || ofOrg >= (b.places+1)/2) {
		b.mu.Unlock()
		return false, false
	}
	w := &waitingBody{org: org, n: n, patient: patient, fits: make(chan struct{})}
	b.waiting = append(b.waiting, w)
	b.mu.Unlock()

	var over <-chan time.Time
	if !patient {
		timeout := time.NewTimer(bodyBudgetWait)
		defer timeout.Stop()
		over = timeout.C
	}
	select {
	case <-w.fits:
		return true, true
	case <-over:
	case <-ctx.Done():
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	i := slices.Index(b.waiting, w)
	if i < 0 {
		return true, true // release charged it just now
	}
	b.waiting = slices.Delete(b.waiting, i, i+1)
	return true, false
}

// tryAdd is add without the wait; b.mu is held. Below totalLimit any org may use
// the budget, up to orgMax. Past it only an org that stays inside its share, or has
// no other body in progress, may use a quarter more than totalLimit.
func (b *bodyBudgetTracker) tryAdd(org bodyTenant, n, own int64) bool {
	if n <= 0 {
		return true
	}
	if b.orgMax > 0 && org.hasKey {
		most := b.orgMax
		if org.backend {
			most = max(most, b.totalLimit/2)
		}
		if held := b.byOrg[org.key]; held > own && n > most-held {
			return false
		}
	}
	if b.totalLimit > 0 && n > b.totalLimit-b.total {
		if b.perOrgLimit <= 0 || n > b.totalLimit+b.totalLimit/4-b.total {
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
	b.total += n
	if b.perOrgLimit > 0 {
		b.byOrg[org.key] += n
	}
	return true
}

// release gives n bytes of org back, and lets each waiting body in that now fits,
// the oldest first. A smaller body can pass an older one that does not fit yet.
func (b *bodyBudgetTracker) release(org bodyTenant, n int64) {
	if n <= 0 {
		return
	}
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
	b.waiting = slices.DeleteFunc(b.waiting, func(w *waitingBody) bool {
		if !b.tryAdd(w.org, w.n, 0) {
			return false
		}
		close(w.fits)
		return true
	})
}

type inFlightBodyReader struct {
	rc       io.ReadCloser
	ctx      context.Context
	tracker  *bodyBudgetTracker
	org      bodyTenant
	small    int64 // a body up to this size is not counted
	read     int64
	charged  atomic.Int64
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
		charge := r.tracker.charge(more, own)
		if _, ok := r.tracker.add(r.ctx, r.org, charge, own); !ok {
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
