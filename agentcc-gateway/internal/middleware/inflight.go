package middleware

import (
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// InFlightLimit bounds concurrent active requests before auth/downstream work
// runs. Saturated requests shed immediately with 503 server_overloaded and
// Retry-After: 1 so load spikes never exhaust Redis pools or turn valid keys
// into 401s (OME-1907). Health probes bypass the cap.
func InFlightLimit(limit int) func(http.Handler) http.Handler {
	if limit <= 0 {
		return func(next http.Handler) http.Handler { return next }
	}
	sem := make(chan struct{}, limit)
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			switch r.URL.Path {
			case "/healthz", "/readyz", "/livez":
				next.ServeHTTP(w, r)
				return
			}
			select {
			case sem <- struct{}{}:
				defer func() { <-sem }()
				next.ServeHTTP(w, r)
			default:
				models.WriteError(w, &models.APIError{
					Status:     http.StatusServiceUnavailable,
					Type:       models.ErrTypeServer,
					Code:       "server_overloaded",
					Message:    "Gateway is temporarily overloaded; retry shortly",
					RetryAfter: "1",
				})
			}
		})
	}
}
