package middleware

import (
	"context"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// GateRefusalObserver is told about each request the key gate (KeyAuth)
// refuses: an IP ACL denial, a missing or unknown key, a key's allowed_ips
// or scope, an org mismatch. Those requests never reach the router or the
// pipeline, so this is the only place they can be traced (TH-15426).
// traceID is the x-agentcc-trace-id the response carries.
type GateRefusalObserver interface {
	ObserveGateRefusal(r *http.Request, traceID string, err *models.APIError)
}

type gateObserverKey struct{}

// ObserveGateRefusals makes observer see the refusals of the key gate it
// wraps. A nil observer leaves the handler as it is.
func ObserveGateRefusals(observer GateRefusalObserver) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		if observer == nil {
			return next
		}
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			ctx := context.WithValue(r.Context(), gateObserverKey{}, observer)
			next.ServeHTTP(w, r.WithContext(ctx))
		})
	}
}

// notifyGateRefusal tells the request's observer, if any, that the gate
// refused it with err. It runs after the refusal is written, so the
// response's trace id header is set.
func notifyGateRefusal(w http.ResponseWriter, r *http.Request, err *models.APIError) {
	if err == nil {
		return
	}
	observer, ok := r.Context().Value(gateObserverKey{}).(GateRefusalObserver)
	if !ok {
		return
	}
	observer.ObserveGateRefusal(r, w.Header().Get("x-agentcc-trace-id"), err)
}
