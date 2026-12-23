package middleware

import (
	"errors"
	"io"
	"net/http"
	"sync"
	"sync/atomic"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ErrInFlightBodyBudgetExceeded is returned by the wrapped request body reader
// when a chunked or unknown-length request body pushes either the per-org or
// total in-flight body byte count past the configured limit.
var ErrInFlightBodyBudgetExceeded = errors.New("in-flight request body byte budget exceeded")

// MaxInFlightBodyBytes returns middleware that bounds the total request body
// bytes currently in progress across all data-plane requests (totalLimit) and
// per authenticated org (perOrgLimit). Requests that would exceed either limit
// are refused with HTTP 503 Service Unavailable and Retry-After: 1.
//
// When both limits are <= 0, the middleware is a no-op.
// Health probes, /-/ control-plane routes, and requests matched by any exempt
// predicate are never counted and never shed.
func MaxInFlightBodyBytes(totalLimit, perOrgLimit int64, exempt ...func(*http.Request) bool) func(http.Handler) http.Handler {
	if totalLimit <= 0 && perOrgLimit <= 0 {
		return func(next http.Handler) http.Handler { return next }
	}
	tracker := &bodyBudgetTracker{
		totalLimit:  totalLimit,
		perOrgLimit: perOrgLimit,
		byOrg:       make(map[string]int64),
	}
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if inFlightUncounted(r, exempt) {
				next.ServeHTTP(w, r)
				return
			}
			var orgID string
			if id, ok := KeyIdentity(r.Context()); ok {
				orgID = id.OrgID
				if orgID == "" && id.KeyID != "" {
					orgID = "key:" + id.KeyID
				}
			}
			if r.ContentLength > 0 {
				if !tracker.tryAdd(orgID, r.ContentLength) {
					writeInFlightBodyExceeded(w)
					return
				}
				defer tracker.release(orgID, r.ContentLength)
				next.ServeHTTP(w, r)
				return
			}
			if r.ContentLength < 0 && r.Body != nil {
				reader := &inFlightBodyReader{
					rc:      r.Body,
					tracker: tracker,
					orgID:   orgID,
				}
				r.Body = reader
				defer func() {
					tracker.release(orgID, reader.charged.Load())
				}()
			}
			next.ServeHTTP(w, r)
		})
	}
}

func writeInFlightBodyExceeded(w http.ResponseWriter) {
	models.WriteError(w, &models.APIError{
		Status:     http.StatusServiceUnavailable,
		Type:       models.ErrTypeServer,
		Code:       "server_overloaded",
		Message:    "Gateway in-flight request body limit exceeded; please retry after backoff",
		RetryAfter: "1",
	})
}

type bodyBudgetTracker struct {
	mu          sync.Mutex
	total       int64
	byOrg       map[string]int64
	totalLimit  int64
	perOrgLimit int64
}

func (b *bodyBudgetTracker) tryAdd(orgID string, n int64) bool {
	if n <= 0 {
		return true
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.totalLimit > 0 && (n > b.totalLimit || n > b.totalLimit-b.total) {
		return false
	}
	if orgID != "" && b.perOrgLimit > 0 && (n > b.perOrgLimit || n > b.perOrgLimit-b.byOrg[orgID]) {
		return false
	}
	b.total += n
	if orgID != "" && b.perOrgLimit > 0 {
		b.byOrg[orgID] += n
	}
	return true
}

func (b *bodyBudgetTracker) release(orgID string, n int64) {
	if n <= 0 {
		return
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	b.total -= n
	if b.total < 0 {
		b.total = 0
	}
	if orgID != "" && b.perOrgLimit > 0 {
		rem := b.byOrg[orgID] - n
		if rem <= 0 {
			delete(b.byOrg, orgID)
		} else {
			b.byOrg[orgID] = rem
		}
	}
}

type inFlightBodyReader struct {
	rc       io.ReadCloser
	tracker  *bodyBudgetTracker
	orgID    string
	charged  atomic.Int64
	exceeded atomic.Bool
}

func (r *inFlightBodyReader) Read(p []byte) (int, error) {
	if r.exceeded.Load() {
		return 0, ErrInFlightBodyBudgetExceeded
	}
	n, err := r.rc.Read(p)
	if n > 0 {
		if !r.tracker.tryAdd(r.orgID, int64(n)) {
			r.exceeded.Store(true)
			return 0, ErrInFlightBodyBudgetExceeded
		}
		r.charged.Add(int64(n))
	}
	return n, err
}

func (r *inFlightBodyReader) Close() error {
	return r.rc.Close()
}
