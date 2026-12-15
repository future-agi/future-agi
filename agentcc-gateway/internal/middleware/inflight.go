package middleware

import (
	"net/http"
	"sync/atomic"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// MaxInFlight returns middleware that sheds excess concurrent requests with
// HTTP 503 Service Unavailable and Retry-After: 1 before auth or quota Redis
// work runs. When limit <= 0, shedding is disabled. Health probes always pass
// through so liveness/readiness checks stay green under overload.
func MaxInFlight(limit int) func(http.Handler) http.Handler {
	if limit <= 0 {
		return func(next http.Handler) http.Handler { return next }
	}
	var current atomic.Int64
	maxAllowed := int64(limit)
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if isHealthProbePath(r.URL.Path) {
				next.ServeHTTP(w, r)
				return
			}
			if current.Add(1) > maxAllowed {
				current.Add(-1)
				models.WriteError(w, &models.APIError{
					Status:     http.StatusServiceUnavailable,
					Type:       models.ErrTypeServer,
					Code:       "server_overloaded",
					Message:    "Gateway is temporarily overloaded; please retry after backoff",
					RetryAfter: "1",
				})
				return
			}
			defer current.Add(-1)
			next.ServeHTTP(w, r)
		})
	}
}

func isHealthProbePath(path string) bool {
	switch path {
	case "/healthz", "/readyz", "/livez":
		return true
	default:
		return false
	}
}
